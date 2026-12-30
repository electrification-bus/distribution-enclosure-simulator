"""``connection/count``: how many physical units a circuit or lugs aggregates.

Every reference capture declares it on every circuit and lugs device, and values it
on the circuits and upstream lugs of those whose trees publish it; the emitter
models it as a commissioning fact, a definition's ``count`` key, published as
written where present and declared but unvalued where absent. A remote CT does
not declare it."""

from __future__ import annotations

import json

import pytest

from ebus_panel_sim import (
    DeviceInstance,
    DeviceManifest,
    Emitter,
    ManifestValidationError,
    PanelDefinition,
    SetterRegistry,
    TickInputs,
    load_reference_capture,
)
from ebus_panel_sim.capture import definition_from_tree

from .conftest import PahoRecorder
from .test_connection import _manifest, _with_metadata
from .test_span_alpha_test_b2_variant import _started, _variant_manifest

_CIRCUIT_TOPIC = "ebus/5/kitchen"
_LUGS_TOPIC = "ebus/5/lugs-upstream"


def _declared(rec: PahoRecorder, device_topic: str) -> dict[str, dict[str, object]]:
    """The properties a device's ``$description`` declares on its ``connection`` node."""
    nodes = json.loads(rec.retained[f"{device_topic}/$description"]).get("nodes", {})
    properties: dict[str, dict[str, object]] = nodes.get("connection", {}).get("properties", {})
    return properties


def _published_to(rec: PahoRecorder, topic: str) -> list[str]:
    """Every payload published to ``topic``, retained or not, empty included."""
    return [payload for t, payload, _qos, _retain in rec.published if t == topic]


def _republished(rec: PahoRecorder, definition: PanelDefinition) -> None:
    em = Emitter.from_definition(definition, SetterRegistry())
    em.start()
    circuits = {i.instance_id: 0.0 for i in definition.manifest.of_class("circuit")}
    em.publish_tick(TickInputs(current_time=0.0, grid_online=True, circuits=circuits))


def test_a_commissioned_count_is_published_on_a_circuit(rec: PahoRecorder) -> None:
    _started(rec, _with_metadata(_variant_manifest(), "kitchen", count="2"))
    assert rec.retained[f"{_CIRCUIT_TOPIC}/connection/count"] == "2"
    assert _declared(rec, _CIRCUIT_TOPIC)["count"] == {
        "name": "Number of physical units aggregated downstream (e.g. microinverters, packs)",
        "datatype": "integer",
    }


def test_a_commissioned_count_is_published_on_lugs(rec: PahoRecorder) -> None:
    _started(rec, _with_metadata(_variant_manifest(), "lugs-upstream", count="2"))
    assert rec.retained[f"{_LUGS_TOPIC}/connection/count"] == "2"
    assert _declared(rec, _LUGS_TOPIC)["count"] == {
        "name": "Number of physical units aggregated up/downstream",
        "datatype": "integer",
    }
    assert _published_to(rec, "ebus/5/lugs-downstream/connection/count") == []


def test_a_zero_count_is_published(rec: PahoRecorder) -> None:
    _started(rec, _with_metadata(_variant_manifest(), "kitchen", count="0"))
    assert rec.retained[f"{_CIRCUIT_TOPIC}/connection/count"] == "0"


def test_a_count_that_is_not_an_integer_is_refused() -> None:
    manifest = _with_metadata(_variant_manifest(), "kitchen", count="2.5")
    with pytest.raises(ManifestValidationError, match="kitchen connection/count"):
        Emitter(manifest, SetterRegistry(), variant="span-alpha-test-b2")


def test_a_connection_without_a_count_declares_it_and_publishes_nothing(
    rec: PahoRecorder,
) -> None:
    _started(rec, _variant_manifest())
    for device_topic in (_CIRCUIT_TOPIC, _LUGS_TOPIC):
        assert "count" in _declared(rec, device_topic)
        assert _published_to(rec, f"{device_topic}/connection/count") == []


@pytest.mark.parametrize("name", ["main32_r202639", "main32_r202645"])
def test_the_span_variant_declares_count_unvalued_on_every_circuit_and_lugs(
    rec: PahoRecorder, name: str
) -> None:
    definition = load_reference_capture(name).definition
    assert definition.variant == "span"
    _republished(rec, definition)
    devices = [
        i.instance_id
        for i in definition.manifest.instances
        if i.entity_class in ("circuit", "lugs")
    ]
    assert devices
    for device_id in devices:
        assert "count" in _declared(rec, f"ebus/5/{device_id}"), device_id
    assert not any(topic.endswith("/connection/count") for topic, *_ in rec.published)


def test_the_reference_variant_declares_count_on_every_circuit_and_lugs(
    rec: PahoRecorder,
) -> None:
    manifest = DeviceManifest(
        instances=tuple(i for i in _manifest().instances if i.entity_class != "pv")
    )
    _started(rec, manifest, variant="reference")
    devices = [i.instance_id for i in manifest.instances if i.entity_class in ("circuit", "lugs")]
    assert devices
    for device_id in devices:
        assert "count" in _declared(rec, f"ebus/5/{device_id}"), device_id
    assert not any(topic.endswith("/connection/count") for topic, *_ in rec.published)


@pytest.mark.parametrize("name", ["r202639-a", "r202639-b", "r202645-a"])
def test_a_remote_ct_declares_no_count(rec: PahoRecorder, name: str) -> None:
    definition = load_reference_capture(name).definition
    _republished(rec, definition)
    (remote_ct,) = definition.manifest.of_class("remote-ct")
    connection = _declared(rec, f"ebus/5/{remote_ct.instance_id}")
    assert "count" not in connection
    if name == "r202645-a":
        assert set(connection) == {"connection-point"}


def _upstream_lugs(definition: PanelDefinition) -> DeviceInstance:
    (lugs,) = (
        i for i in definition.manifest.of_class("lugs") if i.metadata["direction"] == "upstream"
    )
    return lugs


def test_a_capture_reads_the_count_back() -> None:
    definition, _ = definition_from_tree(load_reference_capture("r202639-f").tree)
    assert _upstream_lugs(definition).metadata["count"] == "1"


def test_a_capture_leaves_an_unvalued_count_out() -> None:
    definition, _ = definition_from_tree(load_reference_capture("main32_r202639").tree)
    assert not any(
        "count" in i.metadata
        for i in definition.manifest.instances
        if i.entity_class in ("circuit", "lugs")
    )
