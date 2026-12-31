"""Capture against a real panel's tree: a masked tree-v1 snapshot of a MAIN_32.

The reference capture `main32_r202633` is a live SPAN panel's tree (released
firmware) with every device ID, serial number, postal code and Wi-Fi SSID
replaced and circuit names made generic. The other capture tests start from the
simulator's own output; this one starts from hardware."""

from __future__ import annotations

import pytest

from ebus_panel_sim import Emitter, SetterRegistry, TickInputs, Tree, load_reference_capture
from ebus_panel_sim.capture import definition_from_tree, ticks_from_samples, tree_from_retained

from .conftest import PahoRecorder


def _tree() -> Tree:
    return load_reference_capture("main32_r202633").tree


def _rebuilt(rec: PahoRecorder, mask: bool) -> Tree:
    definition, _ = definition_from_tree(_tree(), mask=mask)
    em = Emitter.from_definition(definition, SetterRegistry())
    em.start()
    circuits = {i.instance_id: 0.0 for i in definition.manifest.of_class("circuit")}
    em.publish_tick(TickInputs(current_time=0.0, grid_online=True, circuits=circuits))
    return tree_from_retained(rec.retained)


def _declared(tree: Tree, device_id: str) -> set[str]:
    nodes = tree[device_id].description.get("nodes", {})
    return {f"{n}/{p}" for n, body in nodes.items() for p in body.get("properties", {})}


def test_the_rebuilt_panel_declares_what_the_real_one_does(rec: PahoRecorder) -> None:
    real, rebuilt = _tree(), _rebuilt(rec, mask=False)
    assert set(rebuilt) == set(real)
    for device_id in real:
        assert rebuilt[device_id].type == real[device_id].type
        assert _declared(rebuilt, device_id) == _declared(real, device_id), device_id


def test_the_masked_definition_loads_and_publishes(rec: PahoRecorder) -> None:
    rebuilt = _rebuilt(rec, mask=True)
    assert len(rebuilt) == len(_tree())


def test_capture_reports_what_the_real_panel_does_not_publish() -> None:
    definition, notes = definition_from_tree(_tree(), mask=False)
    keys = {n.key for n in notes}
    assert {"bess dispatch", "inverter-type", "fed-by"} <= keys
    assert definition.load_shedding is not None
    assert definition.load_shedding.soc_threshold_pct == 49.0


def test_a_sample_of_the_real_tree_becomes_a_replayable_tick(rec: PahoRecorder) -> None:
    tree = _tree()
    definition, _ = definition_from_tree(tree, mask=False)
    (tick,) = ticks_from_samples(tree, [(0.0, tree)], mask=False)
    assert set(tick.circuits) <= {i.instance_id for i in definition.manifest.of_class("circuit")}
    assert tick.bess_communication
    em = Emitter.from_definition(definition, SetterRegistry())
    em.start()
    em.publish_tick(tick)


@pytest.mark.parametrize("mask", [False, True])
def test_a_device_the_panel_names_by_its_id_keeps_that_name(rec: PahoRecorder, mask: bool) -> None:
    """The panel names its battery, inverter, MID and lugs by their device ids. A
    captured definition names each by its published id, so the rebuilt panel does
    too; a circuit named as its ``info/name`` takes the definition's name."""
    real = _tree()
    named_by_id = {i for i, d in real.items() if d.description.get("name") == i}
    assert {real[i].type for i in named_by_id} == {"bess", "pv", "mid", "lugs"}
    definition, _ = definition_from_tree(real, mask=mask)
    for inst in definition.manifest.of_class("circuit"):
        assert inst.description_name is None
    rebuilt = _rebuilt(rec, mask=mask)
    named = [d for d in rebuilt.values() if d.type in ("bess", "pv", "mid", "lugs")]
    assert len(named) == len(named_by_id)
    for device_id, device in rebuilt.items():
        if device.type in ("bess", "pv", "mid", "lugs"):
            assert device.description["name"] == device_id


def test_capture_records_what_the_panel_declares_and_leaves_unvalued(rec: PahoRecorder) -> None:
    """Every circuit of this panel declares pcs/priority and values none, so each
    captured circuit lists it as unvalued and the rebuilt panel leaves it so. A
    settable property is never listed, since a consumer may set it later, nor is
    a connection to another device, which the definition makes or not."""
    definition, _ = definition_from_tree(_tree(), mask=False)
    for inst in definition.manifest.of_class("circuit"):
        unvalued = inst.metadata["unvalued"].split(",")
        assert "pcs/priority" in unvalued
        assert "load-shed/priority" not in unvalued
        assert "connection/feeds-device-id" not in unvalued
    rebuilt = _rebuilt(rec, mask=False)
    for device in rebuilt.values():
        if device.type == "circuit":
            assert device.declares("pcs/priority")
            assert device.value("pcs/priority") is None


def test_capture_notes_an_fsr_value_published_under_a_disabled_enablement() -> None:
    """The emitter values the FSR only while ENABLED, as every captured panel does,
    so a value published under another enablement does not come back. No reference
    capture does this, which is why the note needs its own test: without one,
    never firing would pass."""
    tree = _tree()
    panel = next(d for d in tree.values() if d.type == "distribution-enclosure")
    panel.properties["pcs/feed-import-limit-enablement"] = "DISABLED"
    panel.properties["pcs/feed-import-limit"] = "160.0"
    _definition, notes = definition_from_tree(tree, mask=False)
    (note,) = [n for n in notes if n.key == "feed-import-limit-a"]
    assert "republishes as 0.0" in note.note


def test_capture_notes_the_feedthrough_power_a_definition_cannot_carry() -> None:
    """Feedthrough load is carried only by circuits placed downstream of the lugs.
    A panel's feedthrough is whatever is wired beyond its downstream lugs, which
    has no breaker and appears in no circuit device, so a definition reproducing
    this tree's device set cannot carry it and the replay publishes 0 W there.
    The note is what keeps that from being silent."""
    _definition, notes = definition_from_tree(_tree(), mask=False)
    (note,) = [n for n in notes if n.key == "feedthrough"]
    assert "W, which a definition cannot express" in note.note


def test_a_panel_with_no_feedthrough_is_not_noted() -> None:
    """Most panels feed nothing through, so a note on a zero reading would land on
    every capture of one and say nothing. Without this, noting unconditionally
    passes: the fixture panel's own feedthrough is non-zero."""
    tree = _tree()
    # Identified as ``_lugs`` identifies it: by ``info/direction`` when the panel
    # publishes one, and otherwise by the device id.
    downstream = next(
        d
        for device_id, d in tree.items()
        if d.type == "lugs"
        and ((d.value("info/direction") or "").lower() == "downstream" or "-dn" in device_id)
    )
    downstream.properties["meter/active-power"] = "0.0"
    _definition, notes = definition_from_tree(tree, mask=False)
    assert not [n for n in notes if n.key == "feedthrough"]
