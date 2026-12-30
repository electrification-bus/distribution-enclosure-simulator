"""Capture: a published tree -> a panel definition that reproduces it."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

import pytest

from ebus_panel_sim import (
    BESSConfig,
    CaptureNote,
    Device,
    DeviceInstance,
    DeviceManifest,
    Emitter,
    Leg,
    LoadSheddingConfig,
    ManifestValidationError,
    PanelDefinition,
    SetterRegistry,
    TickInputs,
    Tree,
    Variant,
    dump_ticks,
    legs_for_tabs,
    load_definition,
    load_reference_capture,
    load_ticks,
    reference_capture_names,
)
from ebus_panel_sim.capture import (
    CaptureError,
    capture_live,
    definition_from_tree,
    main,
    ticks_from_samples,
    tree_from_retained,
    tree_from_snapshot,
)

from .conftest import PahoRecorder
from .test_definition import _EXAMPLES, _stable

_TICK = TickInputs(
    current_time=0.0,
    grid_online=True,
    circuits={"placeholder": 0.0},
)


# The example's battery charge in tenths of a kWh, as the panel writes it (the
# example's 6.75 would come back as 6.8), so the charge a capture reads back is
# the one the source started from.
_BESS_CHARGE = {"initial-soe-kwh": "6.8"}


def _source() -> PanelDefinition:
    """The shipped example, with what a tree cannot carry set to capture's defaults:
    branch circuits in the panel, and default BESS dispatch. Load shedding uses the
    threshold the emitter's default shed policy publishes, which capture reads back.
    The battery starts at ``_BESS_CHARGE``."""
    example = load_definition(_EXAMPLES / "forty_tab_minimal.yaml")
    instances = tuple(
        DeviceInstance(
            i.entity_class,
            i.instance_id,
            i.display_name,
            {**i.metadata, "placement": "upstream-of-lugs"}
            if i.entity_class == "circuit"
            else {**i.metadata, **_BESS_CHARGE}
            if i.entity_class == "bess"
            else i.metadata,
        )
        for i in example.manifest.instances
    )
    (bess,) = example.bess_configs
    return PanelDefinition(
        manifest=DeviceManifest(instances=instances),
        bess_configs=(
            BESSConfig(
                instance_id=bess.instance_id,
                nameplate_capacity_kwh=bess.nameplate_capacity_kwh,
                max_charge_w=5000.0,
                max_discharge_w=5000.0,
            ),
        ),
        load_shedding=LoadSheddingConfig(soc_threshold_pct=20.0),
    )


def _publish(rec: PahoRecorder, definition: PanelDefinition) -> dict[str, str]:
    rec.reset()
    emitter = Emitter.from_definition(definition, SetterRegistry())
    emitter.start()
    emitter.publish_tick(_TICK)
    retained = dict(rec.retained)
    emitter.stop()
    return retained


def test_a_captured_definition_reproduces_the_tree(rec: PahoRecorder) -> None:
    original = _publish(rec, _source())
    captured, _notes = definition_from_tree(tree_from_retained(original), mask=False)
    assert _stable(_publish(rec, captured)) == _stable(original)


def test_a_reference_tree_captures_with_assigned_tabs(rec: PahoRecorder) -> None:
    """The reference variant publishes no info/spaces, so tabs are assigned."""
    source = dataclasses.replace(_source(), variant="reference")
    original = _publish(rec, source)
    captured, notes = definition_from_tree(tree_from_retained(original), variant="reference")
    assert "tab-numbers" in {n.key for n in notes}
    retained = _publish(rec, captured)

    def descriptions(tree: dict[str, str]) -> int:
        return sum(t.endswith("/$description") for t in tree)

    assert descriptions(retained) == descriptions(original)


def test_assigned_tabs_put_a_two_pole_circuit_across_both_legs(rec: PahoRecorder) -> None:
    """Where info/spaces is not published, a two-pole circuit is given two spaces
    one above the other, which span both legs, and no space is given twice."""
    source = dataclasses.replace(_source(), variant="reference")
    captured, _ = definition_from_tree(
        tree_from_retained(_publish(rec, source)), variant="reference"
    )
    tabs = [
        tuple(int(t) for t in i.metadata["tab-numbers"].split(","))
        for i in captured.manifest.of_class("circuit")
    ]
    two_pole = [t for t in tabs if len(t) == 2]
    assert two_pole
    assert all(set(legs_for_tabs(t)) == {Leg.L1, Leg.L2} for t in two_pole)
    every = [tab for t in tabs for tab in t]
    assert len(every) == len(set(every))


@pytest.mark.parametrize(
    "spaces",
    [
        pytest.param("39,40", id="one row, as a panel numbered sequentially publishes it"),
        pytest.param("39", id="one space"),
    ],
)
def test_a_two_pole_circuit_the_layout_cannot_hold_is_a_capture_error(
    rec: PahoRecorder, spaces: str
) -> None:
    """A two-pole circuit published on two spaces of one row has no 240 V across it
    in the layout the emitter models, and one on a single space is no two-pole
    breaker, so the definition the tree maps to is refused rather than given legs
    the panel does not have."""
    retained = _publish(rec, _source())
    (topic,) = (t for t, v in retained.items() if t.endswith("/info/spaces") and v == "32,34")
    retained[topic] = spaces
    with pytest.raises(CaptureError, match=r"tab-numbers.*both legs"):
        definition_from_tree(tree_from_retained(retained), mask=False)


@pytest.mark.parametrize("poles", ["0", "3", "4", "2.0", "x"])
def test_a_pole_count_a_split_phase_circuit_cannot_have_is_a_capture_error(
    rec: PahoRecorder, poles: str
) -> None:
    """A circuit's breaker/poles is 1 or 2 on a split-phase panel. Any other value
    is refused naming it, including where info/spaces is not published and the
    spaces would be assigned from it."""
    source = dataclasses.replace(_source(), variant="reference")
    retained = _publish(rec, source)
    topic = next(t for t in sorted(retained) if t.endswith("/breaker/poles"))
    retained[topic] = poles
    with pytest.raises(CaptureError, match="breaker/poles"):
        definition_from_tree(tree_from_retained(retained), variant="reference")


@pytest.mark.parametrize("poles", ["0", "3", "4", "2.0", "x"])
def test_a_pole_count_a_split_phase_circuit_cannot_have_is_refused_on_published_spaces(
    rec: PahoRecorder, poles: str
) -> None:
    """Where the panel publishes ``info/spaces``, a pole count other than 1 or 2 is
    refused too, rather than captured on those spaces as the two-pole circuit they
    could hold, as the two-pole circuit on 32,34 would be."""
    retained = _publish(rec, _source())
    (spaces,) = (t for t, v in retained.items() if t.endswith("/info/spaces") and v == "32,34")
    topic = spaces.removesuffix("/info/spaces") + "/breaker/poles"
    assert retained[topic] == "2"
    retained[topic] = poles
    with pytest.raises(CaptureError, match="breaker/poles"):
        definition_from_tree(tree_from_retained(retained), mask=False)


def test_masking_replaces_every_serial_and_keeps_references(rec: PahoRecorder) -> None:
    source = _source()
    original = _publish(rec, source)
    captured, _ = definition_from_tree(tree_from_retained(original))
    values = [
        v
        for i in captured.manifest.instances
        for v in (i.instance_id, i.display_name, *i.metadata.values())
    ]
    kept = {i.instance_id for i in captured.manifest.instances}
    for inst in source.manifest.instances:
        serial = inst.metadata.get("serial-number")
        if serial:
            assert not any(serial in v for v in values), serial
        if inst.instance_id not in kept:
            assert inst.instance_id not in values, inst.instance_id
    ids = {i.instance_id for i in captured.manifest.instances}
    feeds = [i.metadata["feed"] for i in captured.manifest.instances if "feed" in i.metadata]
    assert feeds and set(feeds) <= ids
    panel = captured.manifest.of_class("panel")[0]
    assert panel.instance_id == "masked-panel"
    assert panel.metadata["postal-code"] == "00000"
    # The masked definition still builds and publishes.
    _publish(rec, captured)


def test_unrecoverable_values_are_reported(rec: PahoRecorder) -> None:
    _, notes = definition_from_tree(tree_from_retained(_publish(rec, _source())))
    keys = {n.key for n in notes}
    assert "bess dispatch" in keys
    assert "inverter-type" in keys


def _snapshot(retained: dict[str, str]) -> dict[str, Any]:
    """The retained tree as a tree-v1 snapshot, numbers under numeric_properties."""
    devices: dict[str, Any] = {}
    for device_id, device in tree_from_retained(retained).items():
        numeric = {
            k: v
            for k, v in device.properties.items()
            if (device.declaration(k) or {}).get("datatype") in ("integer", "float")
        }
        devices[device_id] = {
            "description": device.description,
            "properties": {k: v for k, v in device.properties.items() if k not in numeric},
            "numeric_properties": numeric,
        }
    return {"metadata": {"schema": "tree-v1"}, "devices": devices}


def test_a_tree_v1_snapshot_gives_the_same_definition(rec: PahoRecorder) -> None:
    original = _publish(rec, _source())
    from_retained, _ = definition_from_tree(tree_from_retained(original), mask=False)
    from_snapshot, _ = definition_from_tree(tree_from_snapshot(_snapshot(original)), mask=False)
    assert from_snapshot == from_retained


def test_the_command_line_writes_a_loadable_definition(rec: PahoRecorder, tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(_snapshot(_publish(rec, _source()))))
    out = tmp_path / "panel.yaml"
    assert main(["--from-snapshot", str(snapshot), "-o", str(out)]) == 0
    assert load_definition(out).manifest.of_class("panel")[0].instance_id == "masked-panel"


def _script(definition: PanelDefinition) -> list[TickInputs]:
    """Three ticks a minute apart: the battery link lost on the second, the grid
    down on the third."""
    circuits = [i.instance_id for i in definition.manifest.of_class("circuit")]
    feeds = {i.instance_id: i.metadata["feed"] for i in definition.manifest.of_class("evse")}
    battery = definition.bess_configs[0].instance_id
    out = []
    for n, online in enumerate((True, True, False)):
        powers = {cid: 100.0 * (k + 1) * (n + 1) for k, cid in enumerate(circuits)}
        powers[circuits[-1]] = -1500.0 * (n + 1)  # a backfeeding circuit
        if not online:
            # Shed circuits draw nothing: the emitter sizes battery dispatch on the
            # tick's circuit powers, before relay gating.
            for inst in definition.manifest.of_class("circuit"):
                if inst.metadata["default-priority"] == "OFF_GRID":
                    powers[inst.instance_id] = 0.0
        out.append(
            TickInputs(
                current_time=60.0 * n,
                grid_online=online,
                circuits=powers,
                # Off-grid the EVSE circuits are shed, so the chargers draw nothing.
                evse={e: powers.get(f, 0.0) if online else 0.0 for e, f in feeds.items()},
                bess_communication={battery: "LOST" if n == 1 else "OK"},
            )
        )
    return out


def _run(
    rec: PahoRecorder, definition: PanelDefinition, ticks: list[TickInputs]
) -> list[dict[str, str]]:
    """The retained tree after each tick."""
    rec.reset()
    emitter = Emitter.from_definition(definition, SetterRegistry())
    emitter.start()
    trees = []
    for tick in ticks:
        emitter.publish_tick(tick)
        trees.append(dict(rec.retained))
    emitter.stop()
    return trees


@pytest.mark.parametrize("mask", [False, True])
def test_recorded_ticks_replay_the_same_trees(rec: PahoRecorder, mask: bool) -> None:
    source = _source()
    script = _script(source)
    original = _run(rec, source, script)
    tree = tree_from_retained(original[0])
    samples = [
        (t.current_time, tree_from_retained(r)) for t, r in zip(script, original, strict=True)
    ]
    captured, _ = definition_from_tree(tree, mask=mask)
    replay = _run(rec, captured, ticks_from_samples(tree, samples, mask=mask))

    recorded = ticks_from_samples(tree, samples, mask=mask)
    assert [t.grid_online for t in recorded] == [True, True, False]
    assert [list(t.bess_communication.values()) for t in recorded] == [["OK"], ["LOST"], ["OK"]]
    if not mask:
        assert [_stable(r) for r in replay] == [_stable(r) for r in original]
    else:
        assert [len(r) for r in replay] == [len(r) for r in original]


def test_a_tick_recording_round_trips_through_a_file(tmp_path: Path) -> None:
    ticks = _script(_source())
    path = tmp_path / "ticks.yaml"
    dump_ticks(ticks, path)
    assert load_ticks(path) == ticks


def test_record_needs_a_live_capture(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["--from-snapshot", "x.json", "--record", "3", "-o", str(tmp_path / "p.yaml")])


# --- review fixes ----------------------------------------------------------


def _with_instances(definition: PanelDefinition, *changes: Any) -> PanelDefinition:
    """``definition`` with instances replaced (same id) or appended."""
    by_id = {i.instance_id: i for i in definition.manifest.instances}
    for inst in changes:
        by_id[inst.instance_id] = inst
    return dataclasses.replace(
        definition, manifest=DeviceManifest(instances=tuple(by_id.values()))
    )


def _battery_on_a_breaker() -> PanelDefinition:
    source = _source()
    bess = source.manifest.of_class("bess")[0]
    feed = source.manifest.of_class("circuit")[0].instance_id
    md = {k: v for k, v in bess.metadata.items() if k != "relative-position"}
    return _with_instances(
        source,
        DeviceInstance(
            "bess",
            bess.instance_id,
            bess.display_name,
            {**md, "relative-position": "IN_PANEL", "feed": feed},
        ),
    )


def test_a_null_in_a_snapshot_is_an_unpublished_value(rec: PahoRecorder) -> None:
    snapshot = _snapshot(_publish(rec, _source()))
    circuit = next(
        d
        for d in snapshot["devices"].values()
        if d["description"]["type"] == "energy.ebus.device.circuit"
    )
    circuit["numeric_properties"]["breaker/rating"] = None
    definition, notes = definition_from_tree(tree_from_snapshot(snapshot), mask=False)
    values = [v for i in definition.manifest.instances for v in i.metadata.values()]
    assert "None" not in values
    assert "breaker-rating-a" in {n.key for n in notes}
    _publish(rec, definition)


def test_a_battery_on_a_breaker_stays_on_its_breaker(rec: PahoRecorder) -> None:
    source = _battery_on_a_breaker()
    original = _publish(rec, source)
    captured, _ = definition_from_tree(tree_from_retained(original), mask=False)
    bess = captured.manifest.of_class("bess")[0]
    assert bess.metadata["relative-position"] == "IN_PANEL"
    assert _stable(_publish(rec, captured)) == _stable(original)


def test_a_battery_circuit_is_left_out_of_recorded_ticks(rec: PahoRecorder) -> None:
    source = _battery_on_a_breaker()
    feed = source.manifest.of_class("bess")[0].metadata["feed"]
    retained = _publish(rec, source)
    tree = tree_from_retained(retained)
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert feed not in tick.circuits
    assert tick.circuits


def _foreign_battery(retained: dict[str, str]) -> dict[str, str]:
    """Another publisher's battery on the same broker, outside the panel's tree."""
    bess_topics = {
        t: v for t, v in retained.items() if t.startswith("ebus/5/bess/") and "/$" not in t
    }
    out = dict(retained)
    out["ebus/5/aaa-other-bess/$description"] = retained["ebus/5/bess/$description"]
    for t, v in bess_topics.items():
        out[t.replace("ebus/5/bess/", "ebus/5/aaa-other-bess/")] = v
    return out


def test_other_publishers_do_not_reach_the_ids_or_the_ticks(rec: PahoRecorder) -> None:
    retained = _foreign_battery(_publish(rec, _source()))
    tree = tree_from_retained(retained)
    captured, _ = definition_from_tree(tree)
    assert [i.instance_id for i in captured.manifest.of_class("bess")] == ["bess-1"]
    (tick,) = ticks_from_samples(tree, [(0.0, tree)])
    assert list(tick.bess_communication) == ["bess-1"]


def test_two_enclosures_need_a_root(rec: PahoRecorder) -> None:
    retained = _publish(rec, _source())
    other = {
        t.replace("ebus/5/example-40t-001/", "ebus/5/second-panel/"): v
        for t, v in retained.items()
        if t.startswith("ebus/5/example-40t-001/")
    }
    tree = tree_from_retained({**retained, **other})
    with pytest.raises(CaptureError, match="choose one with root"):
        definition_from_tree(tree)
    captured, _ = definition_from_tree(tree, root="example-40t-001", mask=False)
    assert captured.manifest.of_class("panel")[0].instance_id == "example-40t-001"


def test_a_mid_without_exactly_one_battery_is_reported_not_written(rec: PahoRecorder) -> None:
    source = _source()
    bess = source.manifest.of_class("bess")[0]
    second = DeviceInstance("bess", "bess-two", "Second battery", dict(bess.metadata))
    two = dataclasses.replace(
        _with_instances(source, second),
        bess_configs=(
            *source.bess_configs,
            dataclasses.replace(source.bess_configs[0], instance_id="bess-two"),
        ),
    )
    retained = _publish(
        rec,
        dataclasses.replace(
            two,
            manifest=DeviceManifest(
                instances=tuple(i for i in two.manifest.instances if i.entity_class != "mid")
            ),
        ),
    )
    # Re-add the published MID of the single-battery panel to the two-battery tree.
    single = _publish(rec, source)
    retained.update({t: v for t, v in single.items() if t.startswith("ebus/5/bess-mid/")})
    tree = tree_from_retained(retained)
    tree["example-40t-001"].description.setdefault("children", []).append("bess-mid")
    captured, notes = definition_from_tree(tree, mask=False)
    assert not captured.manifest.of_class("mid")
    assert "mid" in {n.key for n in notes}
    _publish(rec, captured)


def test_masking_names_the_panel_serial_once_and_leaves_short_ids_alone(
    rec: PahoRecorder,
) -> None:
    captured, _ = definition_from_tree(tree_from_retained(_publish(rec, _source())))
    panel = captured.manifest.of_class("panel")[0]
    assert panel.metadata["serial-number"] == "MASKED-PANEL"
    # The example's battery ID is "bess"; its display name keeps its own text.
    assert captured.manifest.of_class("bess")[0].display_name == "Battery"


@pytest.mark.parametrize(
    ("argv", "match"),
    [
        (["--host", "h", "-o", "x.yaml"], "--cafile"),
        (["--host", "h", "--insecure", "--username", "u", "-o", "x.yaml"], "--password"),
        (["--from-snapshot", "s.json", "--ticks-output", "t.yaml", "-o", "x.yaml"], "--record"),
        (["--host", "h", "--insecure", "--record", "-1", "-o", "x.yaml"], "negative"),
    ],
)
def test_the_command_line_rejects_unsafe_or_ignored_options(
    argv: list[str], match: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(argv)
    assert match in capsys.readouterr().err


def test_a_missing_snapshot_is_an_error_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        main(["--from-snapshot", str(tmp_path / "nope.json"), "-o", str(tmp_path / "p.yaml")]) == 2
    )
    assert "error:" in capsys.readouterr().err


class _FakeDevice:
    def __init__(self, description: dict[str, Any], properties: dict[str, dict[str, str]]):
        self.description = description
        self.properties = properties
        self.is_root = "parent" not in description


class _FakeController:
    """Stands in for ``ebus_sdk.Controller``: serves a fixed set of devices."""

    devices: ClassVar[dict[str, _FakeDevice]] = {}
    complete: ClassVar[bool] = True
    last: ClassVar[_FakeController | None] = None

    def __init__(self, mqtt_cfg: dict[str, Any], root_device_id: str | None = None) -> None:
        self.mqtt_cfg = mqtt_cfg
        self.root_device_id = root_device_id
        type(self).last = self

    def set_on_property_changed_callback(self, callback: Any) -> None:
        del callback

    def start_discovery(self) -> None:
        pass

    def get_all_devices(self) -> dict[str, _FakeDevice]:
        return dict(self.devices)

    def is_tree_complete(self, root_id: str) -> bool:
        # A device that is not a distribution enclosure never completes, as a
        # foreign publisher's partial tree would not.
        enclosure = (
            self.devices[root_id].description.get("type", "").endswith("distribution-enclosure")
        )
        return self.complete and enclosure

    def stop(self) -> None:
        pass


def _fake(monkeypatch: pytest.MonkeyPatch, retained: dict[str, str], complete: bool) -> None:
    import ebus_sdk

    tree = tree_from_retained(retained)
    devices = {}
    for device_id, device in tree.items():
        props: dict[str, dict[str, str]] = {}
        for path, value in device.properties.items():
            node, prop = path.split("/", 1)
            props.setdefault(node, {})[prop] = value
        devices[device_id] = _FakeDevice(device.description, props)
    monkeypatch.setattr(_FakeController, "devices", devices)
    monkeypatch.setattr(_FakeController, "complete", complete)
    monkeypatch.setattr(ebus_sdk, "Controller", _FakeController)


def test_capture_live_reads_the_tree_and_passes_the_root(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained = _publish(rec, _source())
    _fake(monkeypatch, retained, complete=True)
    live = capture_live(
        "h", 1883, use_tls=False, root="example-40t-001", settle_s=0, record=2, interval_s=0
    )
    assert live.complete
    assert len(live.samples) == 2
    assert _FakeController.last is not None
    assert _FakeController.last.root_device_id == "example-40t-001"
    captured, _ = definition_from_tree(live.tree, mask=False)
    assert _stable(_publish(rec, captured)) == _stable(retained)


def test_capture_live_reports_an_incomplete_tree(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake(monkeypatch, _publish(rec, _source()), complete=False)
    live = capture_live("h", 1883, use_tls=False, timeout_s=0.3, settle_s=0)
    assert not live.complete


def test_capture_live_on_an_empty_broker_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, complete=False)
    with pytest.raises(CaptureError, match="no devices discovered"):
        capture_live("h", 1883, use_tls=False, timeout_s=0.3, settle_s=0)


def test_generic_names_number_circuits_in_tab_order(rec: PahoRecorder) -> None:
    source = _source()
    captured, _ = definition_from_tree(
        tree_from_retained(_publish(rec, source)), mask=False, generic_names=True
    )
    circuits = captured.manifest.of_class("circuit")
    by_tab = sorted(circuits, key=lambda i: int(i.metadata["tab-numbers"].split(",")[0]))
    assert [c.display_name for c in by_tab] == [f"Circuit {n}" for n in range(1, len(by_tab) + 1)]
    originals = {i.display_name for i in source.manifest.of_class("circuit")}
    assert not originals & {c.display_name for c in circuits}


def test_a_battery_with_no_connection_record_is_noted_not_moved_upstream(
    rec: PahoRecorder,
) -> None:
    retained = {
        t: v for t, v in _publish(rec, _source()).items() if "/connection/fed-by-device-" not in t
    }
    captured, notes = definition_from_tree(tree_from_retained(retained), mask=False)
    bess = captured.manifest.of_class("bess")[0]
    assert bess.metadata["relative-position"] == "IN_PANEL"
    assert "feed" not in bess.metadata
    assert "relative-position" in {n.key for n in notes}
    rebuilt = _publish(rec, captured)
    assert not any("/connection/fed-by-device-" in t for t in rebuilt)


def test_a_feed_outside_the_tree_is_noted_and_recording_survives(rec: PahoRecorder) -> None:
    retained = _publish(rec, _source())
    circuit = next(t.split("/")[2] for t in retained if t.endswith("/info/spaces"))
    retained[f"ebus/5/{circuit}/connection/feeds-device-id"] = "not-in-this-tree"
    tree = tree_from_retained(retained)
    _, notes = definition_from_tree(tree, mask=False)
    assert "feed" in {n.key for n in notes}
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert tick.circuits


def test_completeness_ignores_other_roots_on_the_broker(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained = _publish(rec, _source())
    retained["ebus/5/foreign-bridge/$description"] = json.dumps(
        {"homie": "5.0", "type": "energy.ebus.device.bridge", "nodes": {}}
    )
    _fake(monkeypatch, retained, complete=True)
    live = capture_live("h", 1883, use_tls=False, timeout_s=0.5, settle_s=0)
    assert live.complete


def test_capture_live_refuses_a_username_without_a_password() -> None:
    with pytest.raises(CaptureError, match="needs a password"):
        capture_live("h", 1883, use_tls=False, username="u")


def _variant_source() -> PanelDefinition:
    """The span-alpha-test-b2 example with its circuits in the panel (placement is not
    published, and capture places circuits upstream-of-lugs), and its battery
    starting at ``_BESS_CHARGE``."""
    example = load_definition(_EXAMPLES / "span_alpha_test_b2_minimal.yaml")
    return dataclasses.replace(
        example,
        manifest=DeviceManifest(
            instances=tuple(
                DeviceInstance(
                    i.entity_class,
                    i.instance_id,
                    i.display_name,
                    {**i.metadata, "placement": "upstream-of-lugs"}
                    if i.entity_class == "circuit"
                    else {**i.metadata, **_BESS_CHARGE}
                    if i.entity_class == "bess"
                    else i.metadata,
                )
                for i in example.manifest.instances
            )
        ),
    )


def test_a_span_alpha_test_b2_panel_captures_and_rebuilds(rec: PahoRecorder) -> None:
    source = _variant_source()
    original = _publish(rec, source)
    captured, _ = definition_from_tree(tree_from_retained(original), mask=False)
    assert captured.variant == "span-alpha-test-b2"
    assert [i.instance_id for i in captured.manifest.of_class("remote-ct")] == ["remote-ct-1"]
    circuit = next(
        i for i in captured.manifest.of_class("circuit") if i.instance_id == "circuit-4"
    )
    assert circuit.metadata["feeds-role"] == "SOLAR"
    assert _stable(_publish(rec, captured)) == _stable(original)


def test_masking_a_span_alpha_test_b2_panel_masks_the_site_and_remaps_shared_breakers(
    rec: PahoRecorder,
) -> None:
    """The site's facts are replaced by placeholders, so the masked definition
    still values what the panel valued and reveals none of it."""
    source = load_definition(_EXAMPLES / "span_alpha_test_b2_minimal.yaml")
    original = _publish(rec, source)
    captured, _ = definition_from_tree(tree_from_retained(original))
    panel = captured.manifest.of_class("panel")[0]
    real = source.manifest.of_class("panel")[0].metadata
    for key in ("site-name", "address-lines", "locality", "region", "latitude", "longitude"):
        assert panel.metadata[key] != real[key], key
    assert panel.metadata["latitude"] == panel.metadata["longitude"] == "0.0"
    ids = {i.instance_id for i in captured.manifest.instances}
    for inst in captured.manifest.of_class("circuit"):
        for shared in inst.metadata.get("shared-with-device-ids", "").split(","):
            assert not shared or shared in ids
    _publish(rec, captured)


def test_a_reported_wifi_ssid_is_captured_and_masked(rec: PahoRecorder) -> None:
    source = _variant_source()
    panel = source.manifest.of_class("panel")[0]
    with_ssid = dataclasses.replace(
        source,
        manifest=DeviceManifest(
            instances=tuple(
                dataclasses.replace(i, metadata={**i.metadata, "wifi-ssid": "Home Network"})
                if i is panel
                else i
                for i in source.manifest.instances
            )
        ),
    )
    original = _publish(rec, with_ssid)
    assert original[f"ebus/5/{panel.instance_id}/status/wifi-ssid"] == "Home Network"
    unmasked, _ = definition_from_tree(tree_from_retained(original), mask=False)
    masked, _ = definition_from_tree(tree_from_retained(original))
    assert unmasked.manifest.of_class("panel")[0].metadata["wifi-ssid"] == "Home Network"
    assert masked.manifest.of_class("panel")[0].metadata["wifi-ssid"] == "masked-ssid"


@pytest.mark.parametrize("role", ["GENERATOR", "SUBPANEL", "MIXED"])
def test_a_role_the_variant_cannot_book_is_captured_with_a_note(role: str) -> None:
    """A panel with such a breaker is still captured: the definition keeps the role
    the panel published, and a note names the circuit and says the variant cannot
    book it yet, which is also why the definition will not load under it."""
    tree = load_reference_capture("r202639-b").tree
    branch = next(
        device_id
        for device_id, device in sorted(tree.items())
        if device.type == "circuit" and device.declares("info/spaces")
    )
    tree[branch].properties["connection/feeds-role"] = role

    definition, notes = definition_from_tree(tree)

    circuits = [i for i in definition.manifest.of_class("circuit") if "feeds-role" in i.metadata]
    assert [i.metadata["feeds-role"] for i in circuits] == [role]
    (note,) = [n for n in notes if n.key == "feeds-role"]
    assert note.device == circuits[0].instance_id
    assert role in note.note and "cannot book" in note.note
    with pytest.raises(ManifestValidationError, match=f"{circuits[0].instance_id}.*{role}"):
        Emitter.from_definition(definition, SetterRegistry())


def _hybrid_variant_source() -> PanelDefinition:
    """The span-alpha-test-b2 source with its battery's inverter taking PV and no
    SOLAR circuit, the inverter circuit's role dropped, and the dispatch settings
    capture defaults to, so a rebuilt panel dispatches alike."""
    source = _variant_source()

    def adapted(inst: DeviceInstance) -> DeviceInstance:
        if inst.entity_class == "bess":
            return dataclasses.replace(inst, metadata={**inst.metadata, "inverter-type": "hybrid"})
        if inst.metadata.get("feeds-role") == "SOLAR":
            md = {k: v for k, v in inst.metadata.items() if k != "feeds-role"}
            return dataclasses.replace(inst, metadata=md)
        return inst

    return dataclasses.replace(
        source,
        manifest=DeviceManifest(instances=tuple(adapted(i) for i in source.manifest.instances)),
        bess_configs=(
            BESSConfig(
                instance_id="bess",
                nameplate_capacity_kwh=13.5,
                max_charge_w=5000.0,
                max_discharge_w=5000.0,
            ),
        ),
    )


# 2 kW from the battery's own inverter, while circuit-4, with no role, backfeeds
# 300 W: the variant books that to the site, where the span variant would book
# every producing circuit as solar.
_HYBRID_TICK = TickInputs(
    current_time=0.0,
    grid_online=True,
    circuits={"circuit-1": 121.0, "circuit-2": 60.0, "circuit-3": 0.0, "circuit-4": -300.0},
    evse={"evse": 0.0},
    bess_pv={"bess": 2000.0},
)


@pytest.mark.parametrize("mask", [False, True])
def test_solar_beyond_the_circuits_comes_through_the_only_battery_and_replays(
    rec: PahoRecorder, mask: bool
) -> None:
    """With nothing else in the tree booking solar, the panel's pv less what its
    circuits carry, as the variant books them, is the PV of the battery's
    inverter: the definition writes the battery hybrid, its tick drives that PV,
    and the rebuilt panel publishes the tree the source did."""
    original = _run(rec, _hybrid_variant_source(), [_HYBRID_TICK])
    tree = tree_from_retained(original[-1])
    assert float(tree["example-b2-001"].properties["power-flows/pv"]) == -2000.0
    captured, notes = definition_from_tree(tree, mask=mask)
    (bess,) = captured.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    (note,) = [n for n in notes if n.device == bess.instance_id and n.key == "inverter-type"]
    assert "2000.0 W" in note.note and "written hybrid" in note.note
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=mask)
    assert tick.bess_pv == {bess.instance_id: 2000.0}
    replay = _run(rec, captured, [tick])
    if not mask:
        assert [_stable(r) for r in replay] == [_stable(r) for r in original]


def _solar_role_on_the_evse_feed() -> PanelDefinition:
    """The hybrid source with ``feeds-role`` SOLAR put on the EVSE's feed circuit,
    which is the panel's only roled circuit."""
    source = _hybrid_variant_source()
    (evse,) = source.manifest.of_class("evse")
    feed = evse.metadata["feed"]
    return dataclasses.replace(
        source,
        manifest=DeviceManifest(
            instances=tuple(
                dataclasses.replace(i, metadata={**i.metadata, "feeds-role": "SOLAR"})
                if i.instance_id == feed
                else i
                for i in source.manifest.instances
            )
        ),
    )


@pytest.mark.spec_only
@pytest.mark.parametrize("role", ["SOLAR", "LOADS"])
def test_a_solar_role_on_an_evse_feed_does_not_make_capture_see_solar(
    rec: PahoRecorder, role: str
) -> None:
    """A circuit feeding an EVSE is site whatever its role, and capture reads the
    role the panel books, as the emitter does. So a SOLAR role on the charger's
    breaker neither counts as a solar source, which would stop the battery being
    written hybrid, nor as a solar circuit, which would put the charger's draw into
    the solar the panel reports beyond its circuits. It captures as LOADS does."""
    source = _solar_role_on_the_evse_feed() if role == "SOLAR" else _hybrid_variant_source()
    tick = dataclasses.replace(
        _HYBRID_TICK,
        circuits={**_HYBRID_TICK.circuits, "circuit-3": 1500.0, "circuit-4": 0.0},
        evse={"evse": 1500.0},
    )
    original = _run(rec, source, [tick])
    tree = tree_from_retained(original[-1])
    assert float(tree["example-b2-001"].properties["power-flows/pv"]) == -2000.0
    captured, notes = definition_from_tree(tree, mask=False)
    (bess,) = captured.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    (note,) = [n for n in notes if n.device == bess.instance_id and n.key == "inverter-type"]
    assert "2000.0 W" in note.note and "written hybrid" in note.note
    (recorded,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert recorded.bess_pv == {bess.instance_id: 2000.0}
    if role == "SOLAR":
        (circuit,) = [
            i for i in captured.manifest.of_class("circuit") if "feeds-role" in i.metadata
        ]
        assert circuit.metadata["feeds-role"] == "SOLAR"  # the definition keeps what was published


@pytest.mark.parametrize(
    ("pv", "night_pv"),
    [("-0.5", 0.5), ("0.0", 0.0), ("3.0", -3.0)],
    ids=["sub-watt", "zero", "draw"],
)
def test_a_lone_battery_carries_the_panel_s_solar_whatever_the_tree_reads(
    pv: str, night_pv: float
) -> None:
    """Capture ``r202639-f``'s tree at night: its pv reads under a watt, zero or a
    standby draw. Nothing else in the tree could bring solar to the panel and the
    battery is its only one, so the battery is written hybrid whatever the tree
    reads, and each sample's solar reaches it: the night's figure, signed, and the
    day's 3247 W."""
    day = load_reference_capture("r202639-f").tree
    night = load_reference_capture("r202639-f").tree
    night["masked-panel"].properties["power-flows/pv"] = pv
    definition, notes = definition_from_tree(night, mask=False)
    (bess,) = definition.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    (note,) = [n.note for n in notes if n.device == bess.instance_id and n.key == "inverter-type"]
    assert f"reports {night_pv:.1f} W beyond" in note and "written hybrid" in note
    assert not any(n.key == "power-flows/pv" for n in notes)
    ticks = ticks_from_samples(night, [(0.0, night), (1.0, day)], mask=False)
    assert [t.bess_pv for t in ticks] == [
        {"masked-bess-1": night_pv},
        {"masked-bess-1": 3247.0},
    ]


def _r202639_c_with_pv() -> Tree:
    """Capture ``r202639-c``, a panel with a battery and no SOLAR circuit, reporting
    a 3 W draw in pv."""
    tree = load_reference_capture("r202639-c").tree
    (panel,) = [d for d in tree.values() if d.type == "distribution-enclosure"]
    panel.properties["power-flows/pv"] = "3.0"
    return tree


def _with_solar_circuit(pv: str) -> Tree:
    """Capture ``r202639-f`` with one circuit given the SOLAR role and producing
    1.5 kW, the panel reporting ``pv``."""
    tree = load_reference_capture("r202639-f").tree
    tree["masked-circuit-19"].properties["connection/feeds-role"] = "SOLAR"
    tree["masked-circuit-19"].properties["meter/active-power"] = "1500.0"
    tree["masked-panel"].properties["power-flows/pv"] = pv
    return tree


def _main32_short_of_its_circuit() -> Tree:
    """Capture ``main32_r202639`` without its pv device, its pv reporting 1500 W
    while its PV circuit produces 1565.7 W."""
    tree = _main32_without_its_pv_device()
    _panel_of(tree).properties["power-flows/pv"] = "-1500.0"
    return tree


@pytest.mark.parametrize(
    ("tree_of", "draw"),
    [(_r202639_c_with_pv, -3.0), (_main32_short_of_its_circuit, -65.7)],
    ids=["draw", "short"],
)
def test_a_draw_beyond_the_circuits_is_carried_as_a_draw(
    tree_of: Callable[[], Tree], draw: float
) -> None:
    """A pv reading a standby draw, or booking less than the circuits produce, does
    not decide where the solar goes: nothing else in the tree could bring solar to
    the panel and the battery is its only one, so the battery is written hybrid and
    its tick carries the figure signed, a negative PV."""
    tree = tree_of()
    definition, notes = definition_from_tree(tree, mask=False)
    (bess,) = definition.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    assert not any(n.key == "power-flows/pv" for n in notes)
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert tick.bess_pv == pytest.approx({bess.instance_id: draw})


def _with_solar_lugs(role: str) -> Tree:
    tree = load_reference_capture("r202639-f").tree
    tree["masked-lugs-downstream"].properties["connection/feeds-role"] = role
    return tree


def _main32_without_its_pv_device() -> Tree:
    """Capture ``main32_r202639`` with its pv device and the edge to it removed: its
    battery system meters the site, and its pv reports 56.3 W more than its PV
    circuit produces."""
    tree = load_reference_capture("main32_r202639").tree
    pv_ids = [i for i, d in tree.items() if d.type == "pv"]
    for device_id in pv_ids:
        del tree[device_id]
    for device in tree.values():
        children = device.description.get("children")
        if isinstance(children, list):
            device.description["children"] = [c for c in children if c not in pv_ids]
        if device.value("connection/feeds-device-id") in pv_ids:
            for key in [k for k in device.properties if k.startswith("connection/feeds-device")]:
                del device.properties[key]
    return tree


def _main32_with_a_solar_circuit() -> Tree:
    """Capture ``main32_r202639`` without its pv device, its PV circuit given the
    SOLAR role."""
    tree = _main32_without_its_pv_device()
    (pv_circuit,) = [
        d
        for d in tree.values()
        if d.type == "circuit" and d.value("meter/active-power") == "1565.7"
    ]
    pv_circuit.properties["connection/feeds-role"] = "SOLAR"
    return tree


@pytest.mark.parametrize(
    ("tree_of", "watts", "source"),
    [
        (lambda: _with_solar_circuit("-3500.0"), "2000.0", "1 SOLAR circuit"),
        (lambda: _with_solar_circuit("-1400.0"), "-100.0", "1 SOLAR circuit"),
        (_main32_with_a_solar_circuit, "56.3", "1 SOLAR circuit"),
        (lambda: _with_solar_lugs("SOLAR"), "3247.0", "SOLAR lugs"),
        (lambda: _with_solar_lugs("MIXED"), "3247.0", "MIXED lugs"),
    ],
    ids=["solar circuit", "short solar circuit", "span solar circuit", "solar lugs", "mixed lugs"],
)
def test_solar_beyond_the_circuits_beside_another_solar_source_is_noted_not_captured(
    tree_of: Callable[[], Tree], watts: str, source: str
) -> None:
    """A battery is written hybrid only where nothing else in the tree could bring
    solar to the panel: a circuit commissioned to SOLAR, under any variant, or lugs
    feeding a SOLAR or MIXED node could be the source. That is so whatever the pv
    reports beyond the circuits, here a draw where the panel books less than its
    SOLAR circuit produces."""
    tree = tree_of()
    definition, notes = definition_from_tree(tree, mask=False)
    assert not any(
        i.metadata.get("inverter-type") == "hybrid" for i in definition.manifest.of_class("bess")
    )
    (note,) = [n for n in notes if n.key == "power-flows/pv"]
    assert f"{watts} W" in note.note and source in note.note and "not captured" in note.note
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert tick.bess_pv == {}


@pytest.mark.parametrize("backfeed", ["1.0", "1565.7"])
def test_under_the_span_variant_a_producing_circuit_does_not_stand_in_the_battery_s_way(
    backfeed: str,
) -> None:
    """The span variant books every producing circuit as solar, so what a circuit
    produces is in the circuits already, whatever its size, and the battery takes
    what the panel's pv reports beyond it. Here the stripped MAIN 32's PV circuit
    reads 0 and another circuit backfeeds ``backfeed``, while the panel reports
    1622 W."""
    tree = _main32_without_its_pv_device()
    circuits = sorted(
        i for i, d in tree.items() if d.type == "circuit" and d.declares("info/spaces")
    )
    pv_circuit, other = (
        next(i for i in circuits if tree[i].value("meter/active-power") == "1565.7"),
        next(i for i in circuits if tree[i].value("meter/active-power") != "1565.7"),
    )
    tree[pv_circuit].properties["meter/active-power"] = "0.0"
    tree[other].properties["meter/active-power"] = backfeed
    definition, notes = definition_from_tree(tree, mask=False)
    (bess,) = definition.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    assert not any(n.key == "power-flows/pv" for n in notes)
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert tick.bess_pv == pytest.approx({bess.instance_id: 1622.0 - float(backfeed)})


@pytest.mark.parametrize(
    ("variant", "noted"), [(None, False), ("span-alpha-test-b2", False), ("span", True)]
)
def test_a_requested_variant_the_hardware_does_not_select_is_noted(
    variant: Variant | None, noted: bool
) -> None:
    """The ticks' battery PV is derived as the hardware's variant books circuits,
    whatever variant the definition is written for, so a note says so."""
    tree = load_reference_capture("r202639-f").tree
    _, notes = definition_from_tree(tree, mask=False, variant=variant)
    variant_notes = [n.note for n in notes if n.key == "variant"]
    assert bool(variant_notes) is noted
    if noted:
        assert "span requested" in variant_notes[0]
        assert "span-alpha-test-b2" in variant_notes[0]


def test_once_a_battery_is_hybrid_each_sample_s_remainder_stays_signed() -> None:
    """The tree decides the battery; a later sample showing a standby draw in pv
    gives that battery a negative PV rather than none, and a sample that publishes
    no pv gives it nothing."""
    tree = load_reference_capture("r202639-f").tree
    night = load_reference_capture("r202639-f").tree
    night["masked-panel"].properties["power-flows/pv"] = "5.0"
    unpublished = copy.deepcopy(tree)
    del unpublished["masked-panel"].properties["power-flows/pv"]
    ticks = ticks_from_samples(tree, [(0.0, tree), (1.0, night), (2.0, unpublished)], mask=False)
    assert [t.bess_pv for t in ticks] == [{"masked-bess-1": 3247.0}, {"masked-bess-1": -5.0}, {}]


@pytest.mark.parametrize(
    ("device", "path", "raw"),
    [
        ("masked-panel", "power-flows/pv", "sunny"),
        ("masked-panel", "power-flows/pv", "nan"),
        ("masked-circuit-1", "meter/active-power", "inf"),
    ],
)
def test_a_power_that_is_not_a_finite_number_is_a_capture_error(
    device: str, path: str, raw: str
) -> None:
    tree = load_reference_capture("r202639-f").tree
    tree[device].properties[path] = raw
    with pytest.raises(CaptureError, match=f"{device} {path}: not a finite number"):
        definition_from_tree(tree, mask=False)
    with pytest.raises(CaptureError, match=f"{device} {path}: not a finite number"):
        ticks_from_samples(tree, [(0.0, tree)], mask=False)


def _r202639_f_with_batteries(count: int) -> Tree:
    """Capture ``r202639-f``'s tree with its one battery removed, or copied until the
    panel has ``count``."""
    tree = load_reference_capture("r202639-f").tree
    panel = tree["masked-panel"]
    children: list[str] = panel.description["children"]
    if count == 0:
        for device_id in ("masked-bess-1", "masked-mid-1"):
            del tree[device_id]
        children.remove("masked-bess-1")
    for n in range(2, count + 1):
        copy = dataclasses.replace(
            tree["masked-bess-1"],
            description={**tree["masked-bess-1"].description, "children": []},
        )
        tree[f"masked-bess-{n}"] = copy
        children.append(f"masked-bess-{n}")
    return tree


@pytest.mark.parametrize(("pv", "watts"), [("-3247.0", "3247.0"), ("0.0", "0.0")])
@pytest.mark.parametrize("batteries", [0, 2])
def test_solar_beyond_the_circuits_without_a_single_battery_is_noted_not_captured(
    batteries: int, pv: str, watts: str
) -> None:
    """Only a single battery can be said to bring it to the panel, so with none or
    several the definition writes no battery hybrid, no tick drives it, and a note
    says so, whether the tree's pv reads production or zero."""
    tree = _r202639_f_with_batteries(batteries)
    tree["masked-panel"].properties["power-flows/pv"] = pv
    definition, notes = definition_from_tree(tree, mask=False)
    assert not any(
        i.metadata.get("inverter-type") == "hybrid" for i in definition.manifest.of_class("bess")
    )
    (note,) = [n for n in notes if n.key == "power-flows/pv"]
    assert note.device == "masked-panel"
    assert f"reports {watts} W" in note.note and f"has {batteries} batteries" in note.note
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert tick.bess_pv == {}


_UPSTREAM_PV = "main32_r202639-upstream-pv"

# What the note on each other capture's pv says, where it gets one: why the solar
# it reports beyond what its circuits carry is not captured.
_UNCIRCUITED_PV = {
    "main32_r202639": ("reports 56.3 W", "pv device"),
    "main32_r202633": ("another enclosure", "not captured"),
    "main32_r202645": ("reports -2.9 W", "pv device"),
    "main32_r202645-cascade": ("another enclosure", "not captured"),
}


@pytest.mark.parametrize(
    "name",
    [
        n
        for n in reference_capture_names()
        if n not in ("r202639-c", "r202639-f", "r202645-g", _UPSTREAM_PV)
    ],
)
def test_no_other_capture_puts_solar_behind_a_battery(name: str) -> None:
    """``main32_r202639``'s pv reports 56.3 W more than its PV circuit produces, and
    it publishes a pv device that circuit feeds, so it gets a note and no battery is
    written hybrid. ``main32_r202633``'s pv reads 0, and its pv device no circuit
    feeds sits on a panel whose upstream lugs are fed by another enclosure, so it
    gets the chained panel's note whatever its tree reads, as does
    ``main32_r202645-cascade``'s. ``main32_r202645``'s pv reports -2.9 W beyond
    what its PV circuit produces, and it gets ``main32_r202639``'s note. The other
    captures leave pv unvalued. Each battery keeps the default coupling, noted as defaulted, and no
    tick gives one PV."""
    tree = load_reference_capture(name).tree
    definition, notes = definition_from_tree(tree, mask=False)
    for bess in definition.manifest.of_class("bess"):
        assert "inverter-type" not in bess.metadata
        assert [
            n.note for n in notes if n.device == bess.instance_id and n.key == "inverter-type"
        ] == ["not published; using ac-coupled"]
    pv_notes = [n.note for n in notes if n.key == "power-flows/pv"]
    if name in _UNCIRCUITED_PV:
        (note,) = pv_notes
        assert all(fragment in note for fragment in _UNCIRCUITED_PV[name])
    else:
        assert not pv_notes
    assert all(not t.bess_pv for t in ticks_from_samples(tree, [(0.0, tree)], mask=False))


def test_the_batteries_written_hybrid_are_the_powerwall_3_captures() -> None:
    """``r202639-c``, ``r202639-f`` and ``r202645-g`` each publish one battery whose
    ``info/model`` is Powerwall 3, a battery with its own solar inverter, and
    nothing else that could bring solar to the panel, so each is written hybrid:
    ``r202639-f`` reports 3247 W beyond its circuits and the other two 0.0 W, and
    it is the tree's topology that decides, not that reading. ``r202639-d``'s one
    battery (vendor Lucid) stays ac-coupled because its panel publishes no pv flow,
    so there is no solar beyond its circuits to write anywhere."""
    hybrid = {
        name: bess.metadata.get("model")
        for name in reference_capture_names()
        for bess in definition_from_tree(load_reference_capture(name).tree, mask=False)[
            0
        ].manifest.of_class("bess")
        if bess.metadata.get("inverter-type") == "hybrid"
    }
    assert set(hybrid) == {"r202639-c", "r202639-f", "r202645-g"}
    assert set(hybrid.values()) == {"Powerwall 3"}


def _r202639_c_without_its_battery() -> Tree:
    """Capture ``r202639-c`` with its battery, and the MID under it, removed."""
    tree = load_reference_capture("r202639-c").tree
    panel = _panel_of(tree)
    removed = [i for i, d in tree.items() if d.type in ("bess", "mid")]
    for device_id in removed:
        del tree[device_id]
    panel.description["children"] = [c for c in panel.description["children"] if c not in removed]
    return tree


def test_a_pv_flow_with_no_battery_and_no_unfed_inverter_is_noted() -> None:
    """``r202639-c`` without its battery publishes a pv flow, 0.0 W beyond its
    circuits, with nothing that could carry it: no pv device and no battery. The
    capture still succeeds, a note says why the solar is not captured, and no tick
    gives a battery PV or an inverter production."""
    tree = _r202639_c_without_its_battery()
    _, notes, tick = _captured(tree)
    note = _pv_note(notes)
    assert "0 batteries" in note and "not captured" in note
    assert tick.bess_pv == {}
    assert tick.pv == {}


def test_a_masked_lone_battery_is_carried_under_its_published_id() -> None:
    """Masked, ``r202639-c``'s one battery is written hybrid and its tick's PV is
    keyed by the id the masked definition publishes, and no note names the
    battery or its MID by an original id."""
    tree = load_reference_capture("r202639-c").tree
    originals = [i for i, d in tree.items() if d.type in ("bess", "mid")]
    definition, notes, tick = _captured(tree, mask=True)
    (bess,) = definition.manifest.of_class("bess")
    assert bess.metadata["inverter-type"] == "hybrid"
    assert tick.bess_pv == {bess.instance_id: 0.0}
    assert len(originals) == 2
    assert not any(o in n.note or o == n.device for o in originals for n in notes)


def _upstream_pv() -> tuple[Tree, str, str]:
    """Capture ``main32_r202639-upstream-pv``'s tree, whose pv reports 1560 W that no
    circuit carries, and the ids of its two pv devices in tree order. No circuit
    feeds either, and each publishes the same nominal power."""
    tree = load_reference_capture(_UPSTREAM_PV).tree
    a, b = [i for i, d in tree.items() if d.type == "pv"]
    return tree, a, b


def _panel_of(tree: Tree) -> Device:
    (panel,) = [d for d in tree.values() if d.type == "distribution-enclosure"]
    return panel


def _lugs_of(tree: Tree, direction: str) -> Device:
    (lugs,) = [
        d for d in tree.values() if d.type == "lugs" and d.value("info/direction") == direction
    ]
    return lugs


def _captured(
    tree: Tree, *, mask: bool = False
) -> tuple[PanelDefinition, list[CaptureNote], TickInputs]:
    """The definition ``tree`` captures to, its notes, and the tick sampled from it."""
    definition, notes = definition_from_tree(tree, mask=mask)
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=mask)
    return definition, notes, tick


def _pv_note(notes: Sequence[CaptureNote]) -> str:
    """The text of the one note on ``power-flows/pv``."""
    (note,) = [n.note for n in notes if n.key == "power-flows/pv"]
    return note


def test_solar_beyond_the_circuits_is_the_production_of_the_inverters_no_circuit_feeds() -> None:
    """The panel's pv reports 1560 W beyond what its circuits carry, and two pv
    devices that no circuit feeds publish the same nominal power, so each is given
    half of it as its production, and a note on the panel says the split is the
    capture's, since the panel publishes only the total. The battery takes none of
    it: it keeps the default coupling, noted as defaulted, and no PV of its own."""
    tree, a, b = _upstream_pv()
    definition, notes, tick = _captured(tree)
    assert tick.pv == {a: 780.0, b: 780.0}
    assert tick.bess_pv == {}
    (bess,) = definition.manifest.of_class("bess")
    assert "inverter-type" not in bess.metadata
    assert [
        n.note for n in notes if n.device == bess.instance_id and n.key == "inverter-type"
    ] == ["not published; using ac-coupled"]
    (note,) = [n for n in notes if n.key == "power-flows/pv"]
    (panel,) = definition.manifest.of_class("panel")
    assert note.device == panel.instance_id
    assert "1560.0 W" in note.note and "info/nominal-power" in note.note


def test_the_split_follows_each_inverter_s_nominal_power() -> None:
    tree, a, b = _upstream_pv()
    tree[a].properties["info/nominal-power"] = "3000"
    tree[b].properties["info/nominal-power"] = "1000"
    _, _, tick = _captured(tree)
    assert tick.pv == {a: 1170.0, b: 390.0}


def test_the_inverters_production_adds_back_to_the_solar_exactly() -> None:
    """A third and two thirds of 1537.2 W, each rounded on its own, add up to
    1537.1999999999998, and the smaller with what it leaves to 1537.2000000000003.
    The smaller share is rounded to the solar's own precision and the larger is
    what it leaves, so the two add back to the solar the panel reports, and its pv
    republishes as it was published."""
    tree, a, b = _upstream_pv()
    tree[a].properties["info/nominal-power"] = "3800"
    tree[b].properties["info/nominal-power"] = "7600"
    _panel_of(tree).properties["power-flows/pv"] = "-1537.2"
    definition, _, tick = _captured(tree)
    assert tick.pv == pytest.approx({a: 512.4, b: 1024.8})
    assert sum(tick.pv.values()) == 1537.2
    emitter = Emitter.from_definition(definition, SetterRegistry())
    emitter.start()
    assert emitter.publish_tick(tick).power_flows.pv == -1537.2


def _three_upstream_inverters(powers: tuple[str, str, str]) -> tuple[Tree, tuple[str, str, str]]:
    """``main32_r202639-upstream-pv``'s tree with a third pv device no circuit feeds, a
    copy of its second listed after it, the three rated ``powers`` in tree order."""
    tree, a, b = _upstream_pv()
    c = f"{b}-third"
    tree[c] = copy.deepcopy(tree[b])
    children = _panel_of(tree).description["children"]
    children.insert(children.index(b) + 1, c)
    for device_id, power in zip((a, b, c), powers, strict=True):
        tree[device_id].properties["info/nominal-power"] = power
    return tree, (a, b, c)


@pytest.mark.parametrize(
    ("powers", "solar", "production"),
    [
        pytest.param(
            ("3800", "7600", "3800"),
            "-1537.2",
            (384.29999999999995, 768.6000000000001, 384.29999999999995),
            id="the largest share",
        ),
        pytest.param(
            ("1000", "1000", "1000"),
            "-100.0",
            (33.33333333333334, 33.33333333333333, 33.33333333333333),
            id="the first of a tie",
        ),
    ],
)
def test_of_three_inverters_the_largest_share_produces_what_the_others_leave(
    powers: tuple[str, str, str], solar: str, production: tuple[float, float, float]
) -> None:
    """Each inverter but one produces its share rounded to the solar's own precision,
    and the one with the largest share, the first of several tied, produces what the
    others leave. Split 1:2:1, 1537.2 W gives the 7600 W inverter 768.6000000000001 W;
    split three ways, 100 W gives the first inverter 33.33333333333334 W. Either way
    the three add back to the solar exactly."""
    tree, ids = _three_upstream_inverters(powers)
    _panel_of(tree).properties["power-flows/pv"] = solar
    _, _, tick = _captured(tree)
    assert tick.pv == dict(zip(ids, production, strict=True))
    assert sum(tick.pv.values()) == -float(solar)


def test_a_lone_unfed_inverter_takes_all_of_it_beside_a_circuit_fed_one() -> None:
    """A circuit-fed pv device's production is already in its circuit, so it takes
    none of the remainder, and it does not keep the one no circuit feeds from taking
    all of it."""
    tree, a, b = _upstream_pv()
    consuming = next(
        d
        for d in tree.values()
        if d.type == "circuit"
        and d.declares("info/spaces")
        and float(d.value("meter/active-power") or "0") < 0
    )
    consuming.properties["connection/feeds-device-id"] = b
    definition, _, tick = _captured(tree)
    (fed,) = [i for i in definition.manifest.of_class("pv") if i.instance_id == b]
    assert "feed" in fed.metadata
    assert tick.pv == {a: 1560.0}


@pytest.mark.parametrize("feeds_b", [False, True], ids=["no feed", "feeding b"])
def test_a_producing_circuit_leaves_the_inverters_the_solar_beyond_it(
    rec: PahoRecorder, feeds_b: bool
) -> None:
    """An idle circuit now backfeeds 600 W and the panel's pv reports 2160 W. The
    circuit carries its 600 W already, so it stands in no inverter's way: the
    1560 W beyond it is the production of the inverters no circuit feeds, split
    equally, or all of it the one left where that circuit feeds the other.
    Republished, pv reads the panel's 2160 W and the four flows balance (in the
    snapshot: the span variant publishes grid in whole watts)."""
    tree, a, b = _upstream_pv()
    backfeeding = next(
        d
        for d in tree.values()
        if d.type == "circuit"
        and d.declares("info/spaces")
        and d.value("meter/active-power") == "0.0"
    )
    backfeeding.properties["meter/active-power"] = "600.0"
    if feeds_b:
        backfeeding.properties["connection/feeds-device-id"] = b
    _panel_of(tree).properties["power-flows/pv"] = "-2160"
    definition, notes, tick = _captured(tree)
    assert tick.pv == ({a: 1560.0} if feeds_b else {a: 780.0, b: 780.0})
    assert "1560.0 W" in _pv_note(notes)
    (panel,) = definition.manifest.of_class("panel")
    rec.reset()
    emitter = Emitter.from_definition(definition, SetterRegistry())
    emitter.start()
    flows = emitter.publish_tick(tick).power_flows
    assert float(rec.retained[f"ebus/5/{panel.instance_id}/power-flows/pv"]) == -2160.0
    values = [flows.pv, flows.battery, flows.grid, flows.site]
    assert all(v is not None for v in values)
    assert sum(v for v in values if v is not None) == pytest.approx(0.0, abs=1e-9)


def test_an_inverter_the_upstream_lugs_name_is_one_no_circuit_feeds() -> None:
    """Upstream lugs fed by a pv device put it upstream of the panel, which is where
    the capture takes every inverter no circuit feeds to be."""
    tree, a, b = _upstream_pv()
    upstream = _lugs_of(tree, "UPSTREAM")
    upstream.properties["connection/fed-by-device-id"] = a
    upstream.properties["connection/fed-by-device-type"] = "energy.ebus.device.pv"
    _, _, tick = _captured(tree)
    assert tick.pv == {a: 780.0, b: 780.0}


@pytest.mark.parametrize(
    "power",
    [None, "0", "-5", "nan", "inf", "-inf"],
    ids=["absent", "zero", "negative", "not a number", "infinite", "negative infinite"],
)
def test_an_inverter_without_a_usable_nominal_power_leaves_the_solar_uncaptured(
    power: str | None,
) -> None:
    """Absent, the definition defaults the inverter's nominal power, which the panel
    never published; zero, negative or not a finite number, there is nothing to
    divide the remainder by. Either way it is noted and not captured."""
    tree, _, b = _upstream_pv()
    if power is None:
        del tree[b].properties["info/nominal-power"]
    else:
        tree[b].properties["info/nominal-power"] = power
    _, notes, tick = _captured(tree)
    assert tick.pv == {}
    note = _pv_note(notes)
    assert "nominal-power" in note and "not captured" in note


@pytest.mark.parametrize("power", ["0", "-5", "nan", "inf", "-inf", "sunny"])
def test_an_unusable_nominal_power_is_written_as_the_default_and_noted(power: str) -> None:
    """A published nominal power that is not a finite number greater than zero is no
    rating, so the definition writes the default it writes where none is published,
    and notes the value it could not use, rather than a rating the emitter refuses."""
    tree, _, b = _upstream_pv()
    tree[b].properties["info/nominal-power"] = power
    definition, notes, tick = _captured(tree)
    (pv,) = [i for i in definition.manifest.of_class("pv") if i.instance_id == b]
    assert pv.metadata["nominal-power-w"] == "5000"
    assert [n.note for n in notes if n.device == b and n.key == "nominal-power-w"] == [
        f"{power!r} is not a finite number greater than 0; using 5000"
    ]
    assert tick.pv == {}


def test_a_circuit_fed_inverter_s_unusable_nominal_power_is_written_as_the_default_too() -> None:
    """The default is the definition's, whatever feeds the inverter: a circuit-fed pv
    device publishing a rating of 0 gets it, with the same note."""
    tree, _, b = _upstream_pv()
    consuming = next(
        d
        for d in tree.values()
        if d.type == "circuit"
        and d.declares("info/spaces")
        and float(d.value("meter/active-power") or "0") < 0
    )
    consuming.properties["connection/feeds-device-id"] = b
    tree[b].properties["info/nominal-power"] = "0"
    definition, notes, _ = _captured(tree)
    (fed,) = [i for i in definition.manifest.of_class("pv") if i.instance_id == b]
    assert "feed" in fed.metadata
    assert fed.metadata["nominal-power-w"] == "5000"
    assert [n.note for n in notes if n.device == b and n.key == "nominal-power-w"] == [
        "'0' is not a finite number greater than 0; using 5000"
    ]


def _chained_upstream_pv() -> Tree:
    """Capture ``main32_r202639-upstream-pv`` with its upstream lugs fed by another
    enclosure."""
    tree, _, _ = _upstream_pv()
    _lugs_of(tree, "UPSTREAM").properties["connection/fed-by-device-type"] = (
        "energy.ebus.device.distribution-enclosure"
    )
    return tree


def _main32_r202633_by_day() -> Tree:
    """Capture ``main32_r202633``, whose upstream lugs are fed by another enclosure
    and whose pv device no circuit feeds, with its pv reporting 1 kW of production."""
    tree = load_reference_capture("main32_r202633").tree
    _panel_of(tree).properties["power-flows/pv"] = "-1000.0"
    return tree


@pytest.mark.parametrize(
    "tree_of", [_chained_upstream_pv, _main32_r202633_by_day], ids=["upstream-pv", "r202633"]
)
def test_on_a_chained_panel_the_solar_is_noted_not_captured(tree_of: Callable[[], Tree]) -> None:
    """On a panel fed by another enclosure, pv may report the chain's solar rather
    than this panel's, so none of it is given to this panel's inverters."""
    _, notes, tick = _captured(tree_of())
    assert tick.pv == {}
    assert tick.bess_pv == {}
    note = _pv_note(notes)
    assert "another enclosure" in note and "not captured" in note


def test_a_chained_panel_is_noted_whatever_its_tree_reads() -> None:
    """``main32_r202633`` as captured, its pv reading 0: its upstream lugs are fed
    by another enclosure and its pv device no circuit feeds, so the solar is noted
    and not captured, as by day, though the tree reads none."""
    tree = load_reference_capture("main32_r202633").tree
    assert _panel_of(tree).value("power-flows/pv") == "0"
    _, notes, tick = _captured(tree)
    note = _pv_note(notes)
    assert "another enclosure" in note and "not captured" in note
    assert tick.pv == {}


def test_a_chained_panel_that_publishes_no_pv_flow_notes_the_solar_beyond_its_circuits() -> None:
    """With no pv flow in its tree there is no figure to quote, so the note says the
    panel publishes none, and that the solar beyond its circuits is not captured, and
    why."""
    tree = _chained_upstream_pv()
    del _panel_of(tree).properties["power-flows/pv"]
    _, notes, tick = _captured(tree)
    note = _pv_note(notes)
    assert note.startswith(
        "publishes no pv flow in its tree; the solar beyond its circuits is not captured: "
    )
    assert "another enclosure" in note
    assert tick.pv == {}


def test_downstream_lugs_feeding_a_pv_device_leave_the_solar_uncaptured() -> None:
    """Downstream lugs naming a pv device put it on the feedthrough side, not upstream
    of the panel, where the capture takes an inverter no circuit feeds to be."""
    tree, a, _ = _upstream_pv()
    _lugs_of(tree, "DOWNSTREAM").properties["connection/feeds-device-id"] = a
    _, notes, tick = _captured(tree)
    note = _pv_note(notes)
    assert "downstream lugs" in note and "not captured" in note
    assert tick.pv == {}


@pytest.mark.parametrize("role", ["SOLAR", "MIXED"])
def test_solar_or_mixed_lugs_leave_the_solar_uncaptured(role: str) -> None:
    """Lugs feeding a SOLAR or MIXED node can bring solar no circuit carries, so no
    inverter can be said to bring it."""
    tree, _, _ = _upstream_pv()
    _lugs_of(tree, "DOWNSTREAM").properties["connection/feeds-role"] = role
    _, notes, tick = _captured(tree)
    note = _pv_note(notes)
    assert f"{role} lugs" in note and "not captured" in note
    assert tick.pv == {}


def test_each_sample_s_remainder_is_split_signed() -> None:
    """The tree decides the inverters and their shares. Each sample's remainder is
    split by them, a standby draw giving each a negative production, and a sample
    that publishes no pv gives none."""
    tree, a, b = _upstream_pv()
    night = copy.deepcopy(tree)
    _panel_of(night).properties["power-flows/pv"] = "10.0"
    unpublished = copy.deepcopy(tree)
    del _panel_of(unpublished).properties["power-flows/pv"]
    ticks = ticks_from_samples(tree, [(0.0, tree), (1.0, night), (2.0, unpublished)], mask=False)
    assert [t.pv for t in ticks] == [{a: 780.0, b: 780.0}, {a: -5.0, b: -5.0}, {}]


@pytest.mark.parametrize(
    ("pv", "night_pv", "figure"),
    [
        ("-0.5", 0.25, "reports 0.5 W"),
        ("0.0", 0.0, "reports 0.0 W"),
        ("3.0", -1.5, "reports -3.0 W"),
        (None, None, "publishes no pv flow in its tree"),
    ],
    ids=["sub-watt", "zero", "draw", "unpublished"],
)
def test_a_night_tree_still_gives_the_inverters_each_sample_s_solar(
    pv: str | None, night_pv: float | None, figure: str
) -> None:
    """``main32_r202639-upstream-pv``'s tree captured at night: its pv reads under
    a watt, zero, a standby draw, or is not published. The tree's pv devices no
    circuit feeds take the solar whatever it reads, so the night sample gives each
    its share of the night's figure, signed (none where pv is not published), and
    the day's sample gives each its 780 W. The note quotes the tree's figure, or
    says it published none."""
    day, a, b = _upstream_pv()
    night, _, _ = _upstream_pv()
    if pv is None:
        del _panel_of(night).properties["power-flows/pv"]
    else:
        _panel_of(night).properties["power-flows/pv"] = pv
    ticks = ticks_from_samples(night, [(0.0, night), (1.0, day)], mask=False)
    assert [t.pv for t in ticks] == [
        {} if night_pv is None else {a: night_pv, b: night_pv},
        {a: 780.0, b: 780.0},
    ]
    _, notes = definition_from_tree(night, mask=False)
    note = _pv_note(notes)
    assert "written as the production" in note and note.startswith(figure)
    if pv is None:
        assert "the solar each sample reports beyond its circuits is written" in note


def test_a_masked_capture_s_inverter_ids_are_the_published_ones() -> None:
    """The ticks give production to the inverters the masked definition publishes,
    and the note names them as published, never by an original id."""
    tree, a, b = _upstream_pv()
    definition, notes, tick = _captured(tree, mask=True)
    assert set(tick.pv) == {i.instance_id for i in definition.manifest.of_class("pv")}
    assert all(i in _pv_note(notes) for i in tick.pv)
    assert not any(a in n.note or b in n.note for n in notes)


def _fed_from_the_downstream_lugs(tree: Tree, pv: str) -> None:
    _lugs_of(tree, "DOWNSTREAM").properties["connection/feeds-device-id"] = pv


def _unrated(tree: Tree, pv: str) -> None:
    del tree[pv].properties["info/nominal-power"]


@pytest.mark.parametrize(
    "block", [_fed_from_the_downstream_lugs, _unrated], ids=["downstream lugs", "nominal power"]
)
def test_a_masked_capture_s_note_names_the_inverter_in_the_way_as_published(
    block: Callable[[Tree, str], None],
) -> None:
    """A note saying which inverter keeps the solar from being captured names it as
    the masked definition publishes it, never by its original id."""
    tree, a, b = _upstream_pv()
    block(tree, b)
    definition, notes, _ = _captured(tree, mask=True)
    note = _pv_note(notes)
    assert "not captured" in note
    assert len([i for i in definition.manifest.of_class("pv") if i.instance_id in note]) == 1
    assert not any(a in n.note or b in n.note for n in notes)


@pytest.mark.parametrize("name", reference_capture_names())
def test_only_the_upstream_pv_capture_gives_inverters_production(name: str) -> None:
    tree = load_reference_capture(name).tree
    ticks = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert any(t.pv for t in ticks) is (name == _UPSTREAM_PV)
