"""Generate a panel definition from a published distribution-enclosure tree.

A tree comes from a live broker (``capture_live``), from a ``tree-v1`` snapshot
file (``tree_from_snapshot``), or from a retained-topic map (``tree_from_retained``).
``definition_from_tree`` maps it onto manifest metadata and returns the
definition together with notes on every value it had to default, since a
published tree does not carry everything a definition holds (BESS dispatch
settings, panel size, an inverter's coupling).

Command line::

    panel-sim-capture --host span-<serial>.local --username <serial> --password <pw> \
        --cafile <serial>.crt -o panel.yaml
    panel-sim-capture --from-snapshot snapshot.json -o panel.yaml

Masking is on by default: serial numbers, device IDs, the postal code, the
Wi-Fi SSID and the site's name, address, coordinates and utility meter serial
are replaced. ``--no-mask`` keeps them.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast, get_args

from ebus_devicekit import DeviceInstance, DeviceManifest, SetterRegistry
from ebus_sdk import EBUS_HOMIE_DOMAIN, EBUS_HOMIE_VERSION_MAJOR

from ebus_panel_sim.definition import PanelDefinition, dump_definition, dump_ticks
from ebus_panel_sim.emitter import Emitter, solar_circuits, unbooked_circuit_roles
from ebus_panel_sim.exceptions import ManifestValidationError
from ebus_panel_sim.manifest_physics import (
    _circuit_wire_values,
    _lugs_wire_values,
    _panel_wire_values,
    unvalued_paths,
)
from ebus_panel_sim.native_devices import BESSConfig, LoadSheddingConfig
from ebus_panel_sim.panel_meter import circuit_solar_w
from ebus_panel_sim.shared_hardware import declares_shared_breakers
from ebus_panel_sim.tick_inputs import BESSCommunication, TickInputs
from ebus_panel_sim.wire.profile_loader import Variant, load_profiles

# Derived, not written: the major version is the SDK's to set, and a hardcoded
# "ebus/5" would silently misparse every topic the day it moves.
_DOMAIN = f"{EBUS_HOMIE_DOMAIN}/{EBUS_HOMIE_VERSION_MAJOR}"
_LINK_STATES = frozenset(get_args(BESSCommunication))
_TYPE_PREFIX = "energy.ebus.device."
# The circuits a SPAN panel adds for a commissioned PV or battery system.
_COMMISSIONED_NAMES = {"Commissioned PV System": "pv", "Commissioned Backup System": "backup"}
# Site facts replaced when masking, by placeholders of the same datatype, so a
# masked definition still values what the panel valued.
_SITE_MASKS = {
    "site-name": "Masked Panel",
    "address-lines": "Masked Address",
    "locality": "Masked City",
    "region": "Masked Region",
    "latitude": "0.0",
    "longitude": "0.0",
    "utility-meter-serial-number": "MASKED-METER",
}
_MASKED_SSID = "masked-ssid"
# A shorter original ID masks a display name only when it is the whole name, so
# an ID such as ``bess`` does not rename "Example BESS".
_MIN_EMBEDDED = 6
# The lugs roles under which the node behind a pair of lugs may produce solar.
_SOLAR_LUGS_ROLES = frozenset({"SOLAR", "MIXED"})


@dataclass(slots=True)
class Device:
    """One published device: its ``$description`` and ``node/property`` values."""

    description: dict[str, Any]
    properties: dict[str, str] = field(default_factory=dict)

    @property
    def type(self) -> str:
        return str(self.description.get("type", "")).removeprefix(_TYPE_PREFIX)

    def declares(self, path: str) -> bool:
        return self.declaration(path) is not None

    def declaration(self, path: str) -> dict[str, Any] | None:
        node, _, prop = path.partition("/")
        decl = self.description.get("nodes", {}).get(node, {}).get("properties", {}).get(prop)
        return decl if isinstance(decl, dict) else None

    def value(self, path: str) -> str | None:
        raw = self.properties.get(path)
        return None if raw in (None, "") else raw


Tree = dict[str, Device]


class CaptureError(Exception):
    """A capture that cannot produce a definition."""


@dataclass(frozen=True, slots=True)
class LiveCapture:
    """What ``capture_live`` read: the tree, any recorded samples, and whether the
    tree was complete (every advertised device described) before the timeout."""

    tree: Tree
    samples: list[tuple[float, Tree]]
    complete: bool


@dataclass(frozen=True, slots=True)
class CaptureNote:
    """A value the definition could not take from the tree."""

    device: str
    key: str
    note: str


@dataclass(frozen=True, slots=True)
class _UncircuitedSolar:
    """Where the capture writes the solar a panel reports beyond what its circuits
    carry, decided from the tree's topology. ``watts`` is the tree's own figure, in
    watts, positive while producing, quoted in notes and never consulted by any
    decision. It is None where the tree's panel publishes no ``power-flows/pv``,
    which leaves a destination to decide only where the tree holds ``pv`` devices
    no circuit feeds, so it is never None with ``battery`` set. Exactly one of the
    others is set: ``battery``, the battery it reaches the panel through (its
    original device ID); ``inverters``, the ``pv`` devices no circuit feeds
    (original device IDs), in tree order, each with its share of it in proportion
    to its ``info/nominal-power``, the shares summing to 1 to within float rounding
    (``split`` divides a sample's solar among them so that the parts add back to
    it exactly); or ``unattributed``, why it is written nowhere."""

    watts: float | None
    battery: str | None = None
    inverters: tuple[tuple[str, float], ...] = ()
    unattributed: str = ""

    def split(self, remainder: float) -> dict[str, float]:
        """``remainder`` watts divided among ``inverters`` by their shares, keyed by
        original device ID in tree order, so that the parts add back to it exactly;
        empty where there are no ``inverters``.

        Each inverter but the one with the largest share (the first, should several
        tie) produces its share rounded to a multiple of ``math.ulp(remainder)``,
        and that one produces what the others leave. Every part, and every sum of
        some of them, is then a multiple of that unit no larger in magnitude than
        ``remainder``, which a float holds exactly, so the parts add back to
        ``remainder`` in any order and however Python sums floats, where shares
        each rounded on their own can miss it by a unit. Each part is its share of
        ``remainder`` to within float rounding."""
        if not self.inverters:
            return {}
        unit = math.ulp(remainder)
        rest, _ = max(self.inverters, key=lambda inverter: inverter[1])
        parts = {
            device_id: round(remainder * share / unit) * unit + 0.0
            for device_id, share in self.inverters
            if device_id != rest
        }
        parts[rest] = remainder - sum(parts.values()) + 0.0
        return {device_id: parts[device_id] for device_id, _ in self.inverters}


# ---------------------------------------------------------------------------
# Tree sources
# ---------------------------------------------------------------------------


def tree_from_retained(retained: Mapping[str, str], domain: str = _DOMAIN) -> Tree:
    """A tree from retained ``<domain>/<device>/...`` topics."""
    tree: Tree = {}
    values: dict[str, dict[str, str]] = {}
    prefix = domain.rstrip("/") + "/"
    for topic, payload in retained.items():
        if not topic.startswith(prefix):
            continue
        parts = topic[len(prefix) :].split("/")
        if len(parts) == 2 and parts[1] == "$description":
            tree[parts[0]] = Device(description=json.loads(payload))
        elif len(parts) == 3 and not parts[1].startswith("$"):
            values.setdefault(parts[0], {})[f"{parts[1]}/{parts[2]}"] = payload
    for device_id, props in values.items():
        if device_id in tree:
            tree[device_id].properties = props
    return tree


def tree_from_snapshot(raw: Mapping[str, Any]) -> Tree:
    """A tree from a ``tree-v1`` snapshot: ``{"metadata": {"schema": "tree-v1"},
    "devices": {<id>: {"description": ..., "properties": ..., "numeric_properties": ...}}}``,
    with string/enum/boolean values under ``properties`` and numbers under
    ``numeric_properties``."""
    if raw.get("metadata", {}).get("schema") != "tree-v1":
        raise ValueError("not a tree-v1 snapshot (metadata.schema)")
    tree: Tree = {}
    for device_id, entry in raw.get("devices", {}).items():
        merged = {**entry.get("properties", {}), **entry.get("numeric_properties", {})}
        tree[device_id] = Device(
            description=entry.get("description", {}),
            # A null is an unpublished value, not the string "None".
            properties={k: _wire_str(v) for k, v in merged.items() if v is not None},
        )
    return tree


def capture_live(
    host: str,
    port: int,
    *,
    username: str | None = None,
    password: str | None = None,
    use_tls: bool = True,
    tls_insecure: bool = False,
    tls_ca_cert: str | None = None,
    root: str | None = None,
    timeout_s: float = 30.0,
    settle_s: float = 5.0,
    record: int = 0,
    interval_s: float = 1.0,
) -> LiveCapture:
    """Read a live tree through ``ebus_sdk.Controller``.

    With ``root``, only that device's tree is subscribed. Waits until the tree is
    complete (``Controller.is_tree_complete``) and no new property has appeared
    for ``settle_s``, or until ``timeout_s``. Then takes ``record`` further
    samples, ``interval_s`` apart, each stamped with the wall clock.

    Over TLS without ``tls_ca_cert`` the broker's certificate is not verified,
    whatever ``tls_insecure`` says (``ebus_mqtt_client`` 0.4)."""
    from ebus_sdk import Controller

    mqtt_cfg: dict[str, Any] = {
        "host": host,
        "port": port,
        "use_tls": use_tls,
        "tls_insecure": tls_insecure,
    }
    if tls_ca_cert is not None:
        mqtt_cfg["tls_ca_cert"] = tls_ca_cert
    if username is not None and password is None:
        raise CaptureError("a username needs a password")
    if username is not None:
        mqtt_cfg["authentication"] = {
            "type": "USER_PASS",
            "username": username,
            "password": password,
        }
    controller = Controller(mqtt_cfg=mqtt_cfg, root_device_id=root)
    seen: set[tuple[str, str, str]] = set()
    last_new = time.monotonic()

    def on_property(
        device_id: str, node: str, prop: str, new: str | None, old: str | None
    ) -> None:
        # ``new`` is None where the panel retracted the property's retained value,
        # from ebus-sdk 0.25.0. Either way the triple has been heard from, which is
        # all this tracks: the Controller has already removed the property from the
        # device, so ``snapshot()`` reads it as absent rather than as a value.
        nonlocal last_new
        del new, old
        if (device_id, node, prop) not in seen:
            seen.add((device_id, node, prop))
            last_new = time.monotonic()

    def snapshot() -> Tree:
        # The transport thread writes these dicts while this one reads them, so
        # copy, and retry a copy that a concurrent insert interrupted.
        for _ in range(10):
            try:
                return {
                    device_id: Device(
                        description=dict(d.description or {}),
                        properties={
                            f"{node}/{prop}": _wire_str(value)
                            for node, props in list(d.properties.items())
                            for prop, value in list(props.items())
                        },
                    )
                    for device_id, d in list(controller.get_all_devices().items())
                    if d.description
                }
            except RuntimeError:
                time.sleep(0.01)
        raise CaptureError("the device tree kept changing while it was being read")

    def complete() -> bool:
        devices = controller.get_all_devices()
        # The enclosure(s) a definition can be built from, not every root on the
        # broker: another publisher, or a stale retained device with no
        # $description, must not hold completion back.
        roots = (
            [root]
            if root
            else [
                i
                for i, d in devices.items()
                if d.is_root
                and (d.description or {}).get("type") == _TYPE_PREFIX + "distribution-enclosure"
            ]
        )
        return bool(roots) and all(controller.is_tree_complete(r) for r in roots)

    controller.set_on_property_changed_callback(on_property)
    controller.start_discovery()
    deadline = time.monotonic() + timeout_s
    done = False
    try:
        while time.monotonic() < deadline:
            time.sleep(0.25)
            if complete() and time.monotonic() - last_new >= settle_s:
                done = True
                break
        tree = snapshot()
        if not tree:
            raise CaptureError(f"no devices discovered on {host}:{port} within {timeout_s} s")
        samples: list[tuple[float, Tree]] = []
        for _ in range(record):
            time.sleep(interval_s)
            samples.append((time.time(), snapshot()))
        return LiveCapture(tree=tree, samples=samples, complete=done or complete())
    finally:
        controller.stop()


def _finite(raw: str, device_id: str, path: str) -> float:
    """A published power as a number, refused with a ``CaptureError`` unless it is
    a finite one."""
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        raise CaptureError(f"{device_id} {path}: not a finite number ({raw!r})")
    return value


def _pole_count(raw: str, device_id: str) -> int:
    """A circuit's published ``breaker/poles``, which a split-phase panel's circuit
    has as 1 or 2. Any other value is refused with a ``CaptureError`` naming it,
    rather than with an error about spaces the panel did not publish."""
    if raw not in ("1", "2"):
        raise CaptureError(
            f"{device_id} breaker/poles: a split-phase circuit has 1 or 2 poles ({raw!r})"
        )
    return int(raw)


def _wire_str(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# ---------------------------------------------------------------------------
# Tree -> definition
# ---------------------------------------------------------------------------


def definition_from_tree(
    tree: Tree,
    *,
    variant: Variant | None = None,
    mask: bool = True,
    root: str | None = None,
    generic_names: bool = False,
) -> tuple[PanelDefinition, list[CaptureNote]]:
    """Map a published tree onto a panel definition.

    ``root`` names the distribution enclosure when the tree holds more than one;
    only that enclosure's device tree is read. ``variant`` defaults to
    ``span-alpha-test-b2`` for a panel whose hardware version string selects it,
    ``span`` for any other SPAN panel, and ``reference`` otherwise.
    ``generic_names`` replaces each circuit's name with ``Circuit <n>``, numbered
    in tab order.

    Each device's ``unvalued`` list is minimal: the definition is republished once
    without the lists, driven by one tick sampled from the tree, and a path the
    emitter leaves unvalued anyway is implied and dropped. A definition the emitter
    refuses raises ``CaptureError``, except one with a circuit role
    ``span-alpha-test-b2`` cannot book, which returns with a note and its lists
    untrimmed: that definition is returned before the republish, so the emitter's
    own ``ManifestValidationError`` reaches a caller that loads it.

    A circuit's ``shared-with-device-ids`` keeps only the other circuits in the
    tree, each entry noted that is dropped. Where the variant publishes a
    multi-load breaker as one circuit device per protected circuit, the circuits on
    one must each list all the others, and each is seeded with the largest register
    any of them publishes.

    The solar the panel's ``power-flows/pv`` reports beyond what its circuits carry,
    as the variant its hardware version selects books them, is written where the
    tree's topology puts it. That is decided once, from the tree, so a definition
    and the ticks recorded with it agree, and never from a reading: a tree captured
    at zero, under a watt or at a standby draw decides as a sunny one does, and its
    figure is only quoted in the notes. ``ticks_from_samples`` then writes each
    sample's figure there, signed and at any size:

    - Where the tree holds ``pv`` devices that no circuit feeds, it is their
      production, whether or not the tree's panel publishes ``power-flows/pv``.
      Such an inverter is taken to join the site upstream of the main lugs, the
      one place that is neither a circuit nor the downstream lugs, and each takes
      a share in proportion to its published ``info/nominal-power``, with a note
      saying so, since the panel publishes only the total. Inverters publishing
      the same figure split it equally, to within float rounding, as capture
      ``main32_r202639-upstream-pv``
      shows, whose two inverters each publish 11680. A circuit-fed ``pv`` device
      or a producing circuit does not stand in the way, since its production is
      in the circuits already, and no battery is written hybrid. Whatever the tree
      reads, the solar is reported as a note and not captured where the
      upstream lugs' ``connection/fed-by-device-type`` is another distribution
      enclosure, since this panel's pv may then report the chain's solar; where
      downstream lugs name a ``pv`` device in ``connection/feeds-device-id``,
      which puts it on the feedthrough side; where lugs feed a SOLAR or MIXED
      node, which could bring it; or where one of those inverters publishes no
      ``info/nominal-power``, or one that is not a finite number greater than
      zero, to divide it by. The definition then gives that inverter the default
      ``nominal-power-w`` it gives one that publishes none, noting the value it
      could not use.
    - Otherwise, where the tree's panel publishes ``power-flows/pv``, whatever its
      value, a battery is written ``inverter-type: hybrid`` when nothing else in
      the tree could bring solar to the panel and the battery is the tree's only
      one. Something else could where the tree holds a ``pv`` device, a circuit
      whose ``connection/feeds-role`` is SOLAR, under any variant, or lugs feeding a
      SOLAR or MIXED node; a producing circuit does not stand in the way, since its
      production is in the circuits already. That solar reaches the panel through
      the battery, so it is written as the PV of the battery's inverter: the panel
      does not say whether it is DC-coupled to that inverter or AC-coupled behind
      the battery's gateway, and the two reach it alike. On any other panel that
      publishes ``power-flows/pv`` the solar is reported as a note and not
      captured. A panel that publishes none, with no such inverter, has none to
      write.

    Any other battery is written ``ac-coupled``, with a note that it is not
    published. Where ``variant`` is not the one the hardware version selects, a
    note says the ticks' battery PV and pv devices' production are still derived
    as the latter books circuits."""
    definition, notes = _Mapper(tree, mask, root, generic_names, variant).run()
    if definition.variant == "span-alpha-test-b2" and (
        unbooked := unbooked_circuit_roles(definition.manifest)
    ):
        # The definition keeps the role the panel published, so it records the
        # panel faithfully, but it cannot be republished to trim the lists.
        return definition, [
            *notes,
            *(
                CaptureNote(
                    circuit_id,
                    "feeds-role",
                    f"{role}: variant 'span-alpha-test-b2' cannot book this role's power "
                    "yet, so the definition will not load under it; its unvalued lists "
                    "are left untrimmed",
                )
                for circuit_id, role in unbooked
            ),
        ]
    (tick,) = ticks_from_samples(
        tree, [(0.0, tree)], mask=mask, root=root, variant=definition.variant
    )
    try:
        return _minimal_unvalued(definition, tick), notes
    except ManifestValidationError as exc:
        raise CaptureError(f"the tree maps to a definition the emitter refuses: {exc}") from exc


class _RetainedTransport:
    """An in-memory transport for the emitter: the retained topics, last write wins."""

    def __init__(self) -> None:
        self.retained: dict[str, str] = {}
        self.is_running = True

    def is_connected(self) -> bool:
        return True

    def publish(self, topic: str, data: str, qos: int = 1, retain: bool = False) -> object:
        del qos
        if retain:
            if data == "":
                self.retained.pop(topic, None)
            else:
                self.retained[topic] = data
        return None

    def subscribe(self, sub: str, param: object = None, qos: int = 1) -> object:
        del sub, param, qos
        return None


def _minimal_unvalued(definition: PanelDefinition, tick: TickInputs) -> PanelDefinition:
    """``definition`` with each ``unvalued`` list cut to the paths the emitter would
    otherwise publish."""

    def without_list(inst: DeviceInstance) -> DeviceInstance:
        md = {k: v for k, v in inst.metadata.items() if k != "unvalued"}
        return dataclasses.replace(inst, metadata=md)

    bare = dataclasses.replace(
        definition,
        manifest=DeviceManifest(
            instances=tuple(without_list(i) for i in definition.manifest.instances)
        ),
    )
    transport = _RetainedTransport()
    emitter = Emitter.from_definition(bare, SetterRegistry(), mqttc=transport)
    emitter.start()
    emitter.publish_tick(tick)
    prefix = _DOMAIN + "/"
    valued = {
        tuple(topic[len(prefix) :].split("/", 1))
        for topic in transport.retained
        if topic.startswith(prefix)
    }
    instances: list[DeviceInstance] = []
    for inst in definition.manifest.instances:
        kept = sorted(
            path for path in unvalued_paths(inst.metadata) if (inst.instance_id, path) in valued
        )
        bare_inst = without_list(inst)
        instances.append(
            dataclasses.replace(
                bare_inst, metadata={**bare_inst.metadata, "unvalued": ",".join(kept)}
            )
            if kept
            else bare_inst
        )
    return dataclasses.replace(definition, manifest=DeviceManifest(instances=tuple(instances)))


def ticks_from_samples(
    tree: Tree,
    samples: Sequence[tuple[float, Tree]],
    *,
    mask: bool = True,
    root: str | None = None,
    variant: Variant | None = None,
) -> list[TickInputs]:
    """Replayable ticks from timestamped samples of the same tree.

    Device IDs match ``definition_from_tree(tree, mask=mask)``, and ``variant`` is
    the definition's, defaulting as ``definition_from_tree``'s does. A circuit's power
    is its published ``meter/active-power`` negated back to the publisher's sign
    (positive = consuming); an EVSE draws what the tick gives its feeding circuit; the grid
    is offline when a MID reports ``grid/islanding-state`` ``OFF_GRID`` or
    ``grid/grid-state`` ``DOWN`` or, without a MID, the panel's main relay is
    ``OPEN``; each battery's link is its ``status/communication-state``. Where
    ``definition_from_tree``, deciding from ``tree``'s topology and never from
    what it reads, writes the solar the panel reports beyond its circuits as the
    PV of a battery it writes ``inverter-type: hybrid``, that battery's inverter
    takes as its PV whatever the sample's ``power-flows/pv`` reports beyond what
    its circuits carry. Where it writes that solar as the production of the ``pv``
    devices no circuit feeds, each of them produces the share of it its
    ``info/nominal-power`` gives it in ``tree``, to within float rounding, and the
    one with the largest share what the others leave, so their productions add
    back to that solar exactly. Either is signed and taken at any size, so a
    sample reading zero gives 0, one under a watt that fraction, and one showing a
    standby draw a negative PV or production, whatever ``tree`` read; a sample
    that publishes no pv gives none.

    Only the panel's own device tree is read. A circuit feeding a battery is
    left out: the simulated battery's dispatch already accounts for that power,
    so recording it too would count it twice.

    Under a variant that publishes a multi-load breaker as one circuit device per
    protected circuit (its circuit profile declaring both ``shared-with-device-ids``
    lists), circuits that share a meter, which a panel names in
    ``meter/shared-with-device-ids``, each publish the meter's one reading and
    nothing of their own load, so each is given an equal share of it (of their
    mean, should their readings differ, read a moment apart). The shares add back
    to the reading, to within float rounding, as a tick's circuits on one meter add
    up to what it reads. That reproduces the meter's power and energy, and its
    current in one space or across two with every circuit two-pole. On a tandem or
    quad whose circuits book into the same flow, the flows and lugs, which the
    emitter takes from each circuit's own load, reproduce too, whichever way each
    circuit draws, since a leg's currents add with their signs. What depends on
    how the load divides, which the panel does not publish, cannot:

    - circuits whose roles book them into different flows, such as a SOLAR circuit
      sharing a breaker with a load: ``power-flows/pv`` and ``site`` each take half
      the net reading, and the lugs and busbar follow them;
    - a tandem-quad: its meter reads the mean of its two spaces instead of the
      larger, down to as little as nothing where its circuits draw opposite ways,
      and the lugs' legs move;
    - an EVSE fed by a circuit on a shared breaker draws that circuit's share;
    - a battery's circuit on a shared breaker is left out, as every battery
      circuit is, so the others' shares carry the battery's flow, which its
      dispatch counts again.

    Under any other variant the emitter publishes each circuit's own load, so each
    circuit keeps the reading it published."""
    mapper = _Mapper(tree, mask, root, variant=variant)
    feeds = mapper.feeds()
    solar = mapper.uncircuited_solar
    ticks: list[TickInputs] = []
    for stamp, raw_sample in samples:
        sample = {i: d for i, d in raw_sample.items() if i in mapper.ids}
        circuits = mapper.circuit_powers(sample)
        bess_pv: dict[str, float] = {}
        pv: dict[str, float] = {}
        if (
            solar is not None
            and (solar.battery is not None or solar.inverters)
            and (remainder := mapper.solar_beyond_circuits_w(sample, circuits)) is not None
        ):
            if solar.battery is not None:
                bess_pv[mapper.ids[solar.battery]] = remainder
            pv = {mapper.ids[i]: watts for i, watts in solar.split(remainder).items()}
        evse = {
            mapper.ids[evse_id]: circuits.get(feed, 0.0)
            for evse_id, feed in feeds.items()
            if mapper.tree[evse_id].type == "evse"
        }
        links: dict[str, BESSCommunication] = {}
        for device_id, device in sample.items():
            state = device.value("status/communication-state")
            if device.type == "bess" and state in _LINK_STATES:
                links[mapper.ids[device_id]] = cast("BESSCommunication", state)
        ticks.append(
            TickInputs(
                current_time=stamp,
                grid_online=_grid_online(sample),
                circuits=circuits,
                evse=evse,
                bess_communication=links,
                bess_pv=bess_pv,
                pv=pv,
            )
        )
    return ticks


def _equal_shares(
    circuits: dict[str, float], meters: Sequence[tuple[str, ...]]
) -> dict[str, float]:
    """``circuits`` with each shared meter's reading split equally among the circuits
    publishing it, whose shares add back to the reading to within float rounding."""
    shared = dict(circuits)
    for members in meters:
        readings = [circuits[m] for m in members if m in circuits]
        if not readings:
            continue
        share = sum(readings) / len(readings) / len(readings) + 0.0
        for member in members:
            if member in circuits:
                shared[member] = share
    return shared


def _grid_online(sample: Tree) -> bool:
    mids = [d for d in sample.values() if d.type == "mid"]
    for mid in mids:
        if (
            mid.value("grid/islanding-state") == "OFF_GRID"
            or mid.value("grid/grid-state") == "DOWN"
        ):
            return False
    if mids:
        return True
    panel = next((d for d in sample.values() if d.type == "distribution-enclosure"), None)
    return panel is None or panel.value("status/relay") != "OPEN"


class _Mapper:
    def __init__(
        self,
        tree: Tree,
        mask: bool,
        root: str | None = None,
        generic_names: bool = False,
        variant: Variant | None = None,
    ) -> None:
        self.mask = mask
        self.generic_names = generic_names
        self.notes: list[CaptureNote] = []
        enclosures = sorted(i for i, d in tree.items() if d.type == "distribution-enclosure")
        if root is not None:
            if root not in enclosures:
                raise CaptureError(f"{root!r} is not a distribution enclosure in the tree")
            self.panel_id = root
        elif len(enclosures) == 1:
            self.panel_id = enclosures[0]
        elif enclosures:
            raise CaptureError(
                f"the tree holds {len(enclosures)} distribution enclosures; choose one with "
                f"root: {', '.join(enclosures)}"
            )
        else:
            raise CaptureError("the tree holds no distribution enclosure")
        # Only the panel's own device tree; other publishers on the broker are
        # not part of it.
        self.tree = {i: tree[i] for i in _tree_order(tree, self.panel_id)}
        # The definition's variant, and whether it publishes a multi-load breaker
        # as one circuit device per protected circuit, which share its meter.
        self.variant: Variant = variant or _infer_variant(self.tree[self.panel_id])
        self.profiles = load_profiles(variant=self.variant)
        self.shares_breakers = declares_shared_breakers(self.profiles)
        # A circuit device the panel only measures is a remote-ct, not a branch circuit.
        self.remote_cts = {i for i, d in self.tree.items() if _is_remote_ct(d)}
        self.ids = self._id_map()
        for i in sorted(self.remote_cts):
            extra = sorted(
                set(self.tree[i].description.get("nodes", {})) - {"meter", "connection"}
            )
            if extra:
                self.note(
                    i,
                    "connection-point",
                    f"MONITORED, so captured as a remote-ct; its {', '.join(extra)} "
                    f"{'node is' if len(extra) == 1 else 'nodes are'} not captured",
                )
        self.circuit_numbers = {
            cid: n
            for n, cid in enumerate(
                sorted(
                    (
                        i
                        for i, d in self.tree.items()
                        if d.type == "circuit" and i not in self.remote_cts
                    ),
                    key=lambda i: (_first_tab(self.tree[i].value("info/spaces")), i),
                ),
                start=1,
            )
        }
        # Strings a masked definition must not contain: every original device ID
        # and published serial number.
        self.secrets = {i for i in self.tree if i not in self.ids.values()} | {
            serial for d in self.tree.values() if (serial := d.value("info/serial-number"))
        }
        # Each circuit on a shared breaker -> the other circuits on it, as listed.
        self.siblings = self._siblings()
        # The circuits behind each shared meter, by published ID, where the variant
        # shares one; under any other, each circuit's reading is its own.
        self.shared_meters = self._shared_meters() if self.shares_breakers else []
        # Where tabs are not published, circuits get the lowest free ones above
        # every published tab (`_assign_tabs`).
        self.first_free_tab = 1 + max(
            (t for d in self.tree.values() for t in _tabs(d.value("info/spaces"))), default=0
        )
        self.assigned_tabs: set[int] = set()
        # The circuits feeding a battery, by published ID.
        self.battery_circuits = frozenset(
            feed for der, feed in self.feeds().items() if self.tree[der].type == "bess"
        )
        # The circuits feeding an EVSE, by published ID.
        self.evse_circuits = frozenset(
            feed for der, feed in self.feeds().items() if self.tree[der].type == "evse"
        )
        # Each branch circuit's connection/feeds-role as the panel BOOKS it, by
        # published ID (None for none). A circuit feeding an EVSE is site whatever
        # its role, as the emitter has it, so its role is not booked and brings the
        # panel no solar: both readers below are booking and topology decisions.
        # The definition still keeps the role the panel published, which is written
        # from the wire values, not from here.
        self.circuit_roles = {
            self.ids[i]: (
                None if self.ids[i] in self.evse_circuits else d.value("connection/feeds-role")
            )
            for i, d in self.tree.items()
            if d.type == "circuit" and i not in self.remote_cts
        }
        # The circuits the panel books solar from, by published ID, as the variant
        # its hardware version selects books them.
        self.solar_circuits = solar_circuits(
            _infer_variant(self.tree[self.panel_id]), self.circuit_roles
        )
        # Decided from the tree's topology alone, never from a reading, so a
        # definition and the ticks recorded with it agree on where the panel's
        # uncircuited solar is written: a battery, the pv devices no circuit feeds,
        # or nowhere.
        self.uncircuited_solar = self._uncircuited_solar()

    # -- power -----------------------------------------------------------

    def circuit_powers(self, sample: Tree) -> dict[str, float]:
        """Each branch circuit's power in ``sample``, by published ID, in the
        publisher's sign: its ``meter/active-power`` negated, and each shared meter's
        reading split equally among the circuits publishing it, as a tick gives
        them (``ticks_from_samples``). A circuit feeding a battery is left out,
        since the simulated battery's dispatch accounts for it."""
        circuits: dict[str, float] = {}
        for device_id, device in sample.items():
            power = device.value("meter/active-power")
            published = self.ids.get(device_id)
            if (
                device.type == "circuit"
                and published is not None
                and device_id not in self.remote_cts
                and power is not None
                and published not in self.battery_circuits
            ):
                circuits[published] = -_finite(power, device_id, "meter/active-power") + 0.0
        return _equal_shares(circuits, self.shared_meters)

    def solar_beyond_circuits_w(self, sample: Tree, circuits: Mapping[str, float]) -> float | None:
        """The solar ``sample``'s ``power-flows/pv`` reports beyond what ``circuits``
        carry as the panel books them, positive while producing and negative where
        the panel books less than they carry, or None where it publishes no pv."""
        panel = sample.get(self.panel_id)
        flow = panel.value("power-flows/pv") if panel is not None else None
        if flow is None:
            return None
        pv = -_finite(flow, self.panel_id, "power-flows/pv")
        return pv - circuit_solar_w(circuits, self.solar_circuits) + 0.0

    def _uncircuited_solar(self) -> _UncircuitedSolar | None:
        """Where the solar the tree's panel reports beyond what its circuits carry
        is written, decided from the tree's topology and whether its panel
        publishes ``power-flows/pv``, never from a reading, or None where there is
        nowhere to write it and nothing to note. The tree's own figure, which may be
        zero, under a watt or a standby draw, is only quoted.

        Where the tree holds ``pv`` devices that no circuit feeds, they decide
        (``_inverters_solar``), whether or not its panel publishes ``power-flows/pv``.
        Otherwise, where the panel publishes none, there is no solar to write. Where
        it does, it is the PV of a battery's inverter only where nothing else in the
        tree could bring solar to the panel (``_solar_sources``) and the battery is
        the tree's only one; else it is noted and written nowhere. What a producing
        circuit carries is in the circuits already, so it does not stand in the
        battery's way."""
        watts = self.solar_beyond_circuits_w(self.tree, self.circuit_powers(self.tree))
        fed = self.feeds()
        inverters = [i for i, d in self.tree.items() if d.type == "pv" and i not in fed]
        if inverters:
            return self._inverters_solar(watts, inverters)
        if watts is None:
            return None
        sources = self._solar_sources()
        if sources:
            return _UncircuitedSolar(
                watts=watts,
                unattributed=f"the tree also books solar ({', '.join(sources)}), so no "
                "battery can be said to bring it",
            )
        batteries = [i for i, d in self.tree.items() if d.type == "bess"]
        if len(batteries) != 1:
            return _UncircuitedSolar(
                watts=watts,
                unattributed=f"only a single battery could bring it to the panel, and the "
                f"panel has {len(batteries)} batteries",
            )
        return _UncircuitedSolar(watts=watts, battery=batteries[0])

    def _inverters_solar(self, watts: float | None, inverters: Sequence[str]) -> _UncircuitedSolar:
        """The panel's solar beyond its circuits as the production of ``inverters``,
        the tree's ``pv`` devices that no circuit feeds, in tree order, each taking a
        share in proportion to its ``info/nominal-power``, whatever ``watts``, the
        tree's own figure (None where it publishes no pv), reads. Such an inverter is
        taken to join the site upstream of the main lugs, the one place that is
        neither a circuit nor the downstream lugs. A circuit-fed ``pv`` device or a
        producing circuit does not stand in the way, since its production is in the
        circuits already.

        It is written nowhere, with the first reason that holds, where the upstream
        lugs are fed by another enclosure, whose solar this panel's pv may report;
        where downstream lugs feed a ``pv`` device, which puts it on the
        feedthrough side; where lugs feed a SOLAR or MIXED node, which could bring
        it; or where one of ``inverters`` publishes no ``info/nominal-power``, or one
        that is not a finite number greater than zero, to divide it by."""
        lugs = [d for d in self.tree.values() if d.type == "lugs"]
        # Upstream (main) lugs record what feeds them and downstream (feedthrough)
        # lugs what they feed, so, as in _lugs and _bess, the record says which.
        if any(
            d.value("connection/fed-by-device-type") == _TYPE_PREFIX + "distribution-enclosure"
            for d in lugs
        ):
            return _UncircuitedSolar(
                watts=watts,
                unattributed="the upstream lugs are fed by another enclosure, whose solar "
                "this panel's pv may report",
            )
        for device in lugs:
            target = device.value("connection/feeds-device-id")
            if target is not None and target in self.tree and self.tree[target].type == "pv":
                return _UncircuitedSolar(
                    watts=watts,
                    unattributed=f"the downstream lugs feed pv device {self.ids[target]}, "
                    "which is not upstream of the lugs",
                )
        if roles := self._solar_lugs():
            return _UncircuitedSolar(
                watts=watts,
                unattributed=f"the tree also books solar ({', '.join(roles)}), so no "
                "inverter can be said to bring it",
            )
        ratings: list[tuple[str, float]] = []
        for device_id in inverters:
            rating = _nominal_power_w(self.tree[device_id])
            if rating is None:
                return _UncircuitedSolar(
                    watts=watts,
                    unattributed=f"pv device {self.ids[device_id]} publishes no usable "
                    "info/nominal-power to divide it by",
                )
            ratings.append((device_id, rating))
        total = sum(rating for _, rating in ratings)
        return _UncircuitedSolar(
            watts=watts, inverters=tuple((i, rating / total) for i, rating in ratings)
        )

    def _solar_sources(self) -> list[str]:
        """What in the tree, besides a battery, could bring solar to the panel, from
        its topology alone: ``pv`` devices, circuits commissioned to solar (their
        ``connection/feeds-role`` SOLAR, whatever the variant), and lugs feeding a
        SOLAR or MIXED node (``_solar_lugs``). A producing circuit is none of these:
        what it produces is in the circuits already. Nor is a circuit feeding an
        EVSE, whatever its role, since a charger is a load: ``circuit_roles`` has
        already dropped its role."""
        sources: list[str] = []
        if devices := sum(d.type == "pv" for d in self.tree.values()):
            sources.append(f"{devices} pv device{'s' * (devices > 1)}")
        if roles := sum(role == "SOLAR" for role in self.circuit_roles.values()):
            sources.append(f"{roles} SOLAR circuit{'s' * (roles > 1)}")
        return sources + self._solar_lugs()

    def _solar_lugs(self) -> list[str]:
        """``SOLAR lugs`` or ``MIXED lugs`` for each pair of lugs feeding such a node,
        whatever their direction, sorted."""
        return sorted(
            f"{role} lugs"
            for d in self.tree.values()
            if d.type == "lugs" and (role := d.value("connection/feeds-role")) in _SOLAR_LUGS_ROLES
        )

    # -- ids -------------------------------------------------------------

    def _id_map(self) -> dict[str, str]:
        """Original device ID -> published ID. Identity unless masking."""
        if not self.mask:
            return {i: i for i in self.tree}
        out: dict[str, str] = {self.panel_id: "masked-panel"}
        counters: dict[str, int] = {}
        circuits = sorted(
            (i for i, d in self.tree.items() if d.type == "circuit" and i not in self.remote_cts),
            key=lambda i: (_first_tab(self.tree[i].value("info/spaces")), i),
        )
        for n, cid in enumerate(circuits, start=1):
            out[cid] = f"circuit-{n}"
        for n, rid in enumerate(sorted(self.remote_cts), start=1):
            out[rid] = rid if rid.startswith("remote-ct-") else f"remote-ct-{n}"
        for device_id, device in sorted(self.tree.items()):
            if device_id in out:
                continue
            kind = device.type
            if kind == "lugs":
                out[device_id] = device_id if device_id.startswith("lugs-") else _lugs_id(device)
            else:
                counters[kind] = counters.get(kind, 0) + 1
                out[device_id] = f"{kind}-{counters[kind]}"
        return out

    def _serial(self, entity_class: str, device_id: str, raw: str | None) -> str | None:
        if raw is None or not self.mask:
            return raw
        return f"MASKED-{self.ids[device_id].removeprefix('masked-').upper()}"

    def _name(self, device_id: str, raw: str) -> str:
        """A display name, replaced by the masked ID if it embeds an original ID
        or serial."""
        name = raw.lower()
        if self.mask and any(
            secret.lower() == name or (len(secret) >= _MIN_EMBEDDED and secret.lower() in name)
            for secret in self.secrets
        ):
            return self.ids[device_id]
        return raw

    def note(self, device_id: str, key: str, text: str) -> None:
        self.notes.append(CaptureNote(self.ids.get(device_id, device_id), key, text))

    def _siblings(self) -> dict[str, tuple[str, ...]]:
        """Each circuit on a shared breaker, by device ID, with the other circuits
        its ``meter/shared-with-device-ids`` lists, in the panel's order.

        An entry, read without the spaces around it, that is not another circuit
        in the tree is dropped, with a note that counts rather than names it, since
        the name may be an unmasked ID."""
        circuits = [
            i for i, d in self.tree.items() if d.type == "circuit" and i not in self.remote_cts
        ]
        siblings: dict[str, tuple[str, ...]] = {}
        for cid in circuits:
            listed = self.tree[cid].value("meter/shared-with-device-ids")
            entries = [o.strip() for o in (listed or "").split(",") if o.strip()]
            kept = tuple(o for o in entries if o != cid and o in circuits)
            if dropped := len(entries) - len(kept):
                self.note(
                    cid,
                    "shared-with-device-ids",
                    f"{dropped} of the {len(entries)} listed "
                    f"{'is' if dropped == 1 else 'are'} not another circuit in the tree; "
                    "dropped",
                )
            if kept:
                siblings[cid] = kept
        return siblings

    def _shared_meters(self) -> list[tuple[str, ...]]:
        """The circuits behind each shared meter, by published ID. Each circuit on a
        breaker must list all the others, as a panel's do and as the emitter
        requires; a ``CaptureError`` says which do not."""
        for cid, kept in self.siblings.items():
            breaker = {cid, *kept}
            for other in kept:
                if {other, *self.siblings.get(other, ())} != breaker:
                    raise CaptureError(
                        f"{self.ids[cid]} and {self.ids[other]} disagree about which "
                        "circuits share their breaker"
                    )
        return sorted(
            {
                tuple(sorted(self.ids[m] for m in (cid, *kept)))
                for cid, kept in self.siblings.items()
            }
        )

    def _register(self, cid: str, path: str) -> str | None:
        """The energy register ``path`` the circuit publishes. Where the variant
        shares breakers, circuits on one publish its one register, read a moment
        apart, so it is the largest any of them publishes."""
        breaker = (cid, *self.siblings.get(cid, ())) if self.shares_breakers else (cid,)
        values = [value for m in breaker if (value := self.tree[m].value(path)) is not None]
        return max(values, key=float) if values else None

    # -- run -------------------------------------------------------------

    def run(self) -> tuple[PanelDefinition, list[CaptureNote]]:
        feeds = self.feeds()
        self._note_dangling_feeds()
        solar = self.uncircuited_solar
        if solar is not None and (solar.inverters or solar.unattributed):
            # The tree's figure is quoted where it publishes one; it decided nothing.
            published = solar.watts is not None
            lead = (
                f"reports {solar.watts:.1f} W of solar beyond what its circuits carry"
                if published
                else "publishes no pv flow in its tree"
            )
            if solar.inverters:
                subject = (
                    "" if published else "the solar each sample reports beyond its circuits is "
                )
                text = (
                    f"{lead}; {subject}written as the production of the pv devices no circuit "
                    f"feeds ({', '.join(self.ids[i] for i, _ in solar.inverters)}), in "
                    "proportion to their info/nominal-power, since the panel publishes "
                    "only the total"
                )
            elif published:
                text = f"{lead}; {solar.unattributed}; not captured"
            else:
                text = (
                    f"{lead}; the solar beyond its circuits is not captured: {solar.unattributed}"
                )
            self.note(self.panel_id, "power-flows/pv", text)
        inferred = _infer_variant(self.tree[self.panel_id])
        if self.variant != inferred:
            self.note(
                self.panel_id,
                "variant",
                f"{self.variant} requested, where the panel's hardware version selects "
                f"{inferred}; the solar its pv reports beyond its circuits, and so any "
                "battery's PV or pv device's production in the ticks, is still taken as "
                f"{inferred} books circuits",
            )
        instances = [self._described(self.panel_id, self._panel())]
        bess_configs: list[BESSConfig] = []
        batteries = sum(d.type == "bess" for d in self.tree.values())
        for device_id in self.tree:
            device = self.tree[device_id]
            kind = device.type
            if kind == "circuit" and device_id in self.remote_cts:
                instances.append(
                    self._described(
                        device_id,
                        DeviceInstance("remote-ct", self.ids[device_id], "Service CT", {}),
                    )
                )
            elif kind == "circuit":
                instances.append(self._described(device_id, self._circuit(device_id, device)))
            elif kind == "lugs":
                instances.append(self._described(device_id, self._lugs(device_id, device)))
            elif kind == "bess":
                inst, cfg = self._bess(device_id, device, feeds)
                instances.append(self._described(device_id, inst))
                bess_configs.append(cfg)
            elif kind == "pv":
                instances.append(self._described(device_id, self._pv(device_id, device, feeds)))
            elif kind == "evse":
                instances.append(self._described(device_id, self._evse(device_id, device, feeds)))
            elif kind == "mid":
                if batteries == 1:
                    instances.append(self._described(device_id, self._mid(device_id, device)))
                else:
                    self.note(
                        device_id,
                        "mid",
                        f"a definition hosts a MID under exactly one BESS, and the panel "
                        f"has {batteries}; skipped",
                    )
            elif kind != "distribution-enclosure":
                self.note(device_id, "type", f"unsupported device type {kind!r}; skipped")
        return (
            PanelDefinition(
                manifest=DeviceManifest(instances=tuple(instances)),
                variant=self.variant,
                bess_configs=tuple(bess_configs),
                load_shedding=self._load_shedding(),
            ),
            self.notes,
        )

    def _described(self, device_id: str, inst: DeviceInstance) -> DeviceInstance:
        """``inst`` as the device was published: its ``$description.name`` where the
        definition's name would not reproduce it, and the properties it declares
        and leaves unvalued.

        A device named by its own id is named by its published (masked) id; one
        named as its ``info/name`` follows the definition's name."""
        device = self.tree[device_id]
        unvalued = self._unvalued(device, inst.entity_class)
        if unvalued:
            inst = dataclasses.replace(inst, metadata={**inst.metadata, "unvalued": unvalued})
        raw = device.description.get("name")
        if not isinstance(raw, str) or not raw or raw == device.value("info/name"):
            return inst
        name = self.ids[device_id] if raw == device_id else self._name(device_id, raw)
        if name == inst.display_name:
            return inst
        return dataclasses.replace(inst, description_name=name)

    def _unvalued(self, device: Device, entity_class: str) -> str:
        """The paths the device declares and leaves unvalued, comma-separated,
        before :func:`_minimal_unvalued` drops those nothing would value. A settable
        property is left out: a consumer may set it later."""
        profile = self.profiles.get(entity_class)
        if profile is None:
            return ""
        return ",".join(
            sorted(
                path
                for cap_name, cap in profile.capabilities.items()
                for key, prop in cap.properties.items()
                if not prop.settable
                and device.declares(path := f"{cap_name}/{key}")
                and device.properties.get(path) is None
            )
        )

    def _load_shedding(self) -> LoadSheddingConfig | None:
        """The off-grid SOC shed threshold from the panel's published shed policy."""
        raw = self.tree[self.panel_id].value("shed/policy")
        if raw is None:
            return None
        try:
            threshold = json.loads(raw)["parameters"]["soc-threshold-shed"]
            return LoadSheddingConfig(soc_threshold_pct=float(threshold))
        except (ValueError, KeyError, TypeError):
            self.note(self.panel_id, "shed/policy", "no soc-threshold-shed; not captured")
            return None

    def feeds(self) -> dict[str, str]:
        """DER device ID -> the published ID of the circuit feeding it, for DERs
        in the panel's tree."""
        out: dict[str, str] = {}
        for device_id, device in self.tree.items():
            target = device.value("connection/feeds-device-id")
            if target is not None and device.type == "circuit" and target in self.tree:
                out[target] = self.ids[device_id]
        return out

    def _note_dangling_feeds(self) -> None:
        for device_id, device in self.tree.items():
            target = device.value("connection/feeds-device-id")
            if target is not None and device.type == "circuit" and target not in self.tree:
                self.note(device_id, "feed", "feeds a device the captured tree does not contain")

    # -- per class -------------------------------------------------------

    def _panel(self) -> DeviceInstance:
        pid, d = self.panel_id, self.tree[self.panel_id]
        md: dict[str, str] = {}
        self._put(md, pid, "vendor-name", d.value("info/vendor-name"), "unknown")
        md["serial-number"] = (
            self._serial("panel", pid, d.value("info/serial-number")) or (self.ids[pid])
        )
        self._put(md, pid, "firmware-version", d.value("info/firmware-version"), "unknown")
        self._put(md, pid, "hardware-version", d.value("info/hardware-version"), "unknown")
        model = d.value("info/model") or "UNKNOWN"
        md["panel-model"] = model
        tabs = [
            t
            for dev in self.tree.values()
            if dev.type == "circuit"
            for t in _tabs(dev.value("info/spaces"))
        ]
        size = re.search(r"(\d+)$", model)
        if size:
            md["panel-size"] = size.group(1)
        else:
            md["panel-size"] = str(max(tabs, default=40))
            self.note(pid, "panel-size", f"not published; using {md['panel-size']}")
        rating = d.value("breaker/rating")
        if rating is not None:
            md["main-breaker-rating-a"] = _int_str(rating)
        postal = d.value("status/postal-code")
        md["postal-code"] = "00000" if self.mask or postal is None else postal
        if postal is None:
            self.note(pid, "postal-code", "not published; using 00000")
        self._put(md, pid, "time-zone", d.value("status/time-zone"), "UTC")
        if (ssid := d.value("status/wifi-ssid")) is not None:
            md["wifi-ssid"] = _MASKED_SSID if self.mask else ssid
        if (operator := d.value("pcs/operator-import-limit-enablement")) is not None:
            md["operator-import-limit-enablement"] = operator
        if (enablement := d.value("pcs/off-grid-import-limit-enablement")) is not None:
            md["off-grid-import-limit-enablement"] = enablement
            if (limit := d.value("pcs/off-grid-import-limit")) is not None:
                md["off-grid-import-limit-a"] = limit
        # The FSR and the two PCS flags. Without these a captured definition
        # republishes an uncommissioned panel: the emitter derives
        # ``pcs/import-limit`` and ``pcs/binding-constraint`` from the FSR, so a
        # missing FSR silently takes three more paths down with it.
        if (feed := d.value("pcs/feed-import-limit-enablement")) is not None:
            md["feed-import-limit-enablement"] = feed
            if (feed_limit := d.value("pcs/feed-import-limit")) is not None:
                md["feed-import-limit-a"] = feed_limit
                # The emitter values the limit only while ENABLED, as the panels do,
                # so a value published under any other enablement does not come back.
                # None of the captures does this; the note is here so that if one
                # ever does, the value is not lost without a word.
                if feed != "ENABLED" and _finite(feed_limit, pid, "pcs/feed-import-limit"):
                    self.note(
                        pid,
                        "feed-import-limit-a",
                        f"published {feed_limit} while the limit is {feed}, which republishes "
                        "as 0.0: the limit is valued only while ENABLED",
                    )
        if (pcs_enabled := d.value("pcs/enabled")) is not None:
            md["pcs-enabled"] = pcs_enabled
        if (pcs_active := d.value("pcs/active")) is not None:
            md["pcs-active"] = pcs_active
        voltage = d.value("meter/voltage-a")
        if voltage is not None and float(voltage) > 0:
            md["line-voltage-v"] = voltage
            md["service-voltage-v"] = str(2 * float(voltage))
        if any(dev.type == "mid" for dev in self.tree.values()):
            md["islandable"] = "true"
        md.update(self._wire_values(d, _panel_wire_values))
        return DeviceInstance(
            "panel", self.ids[pid], self._name(pid, str(d.description.get("name", pid))), md
        )

    def _assign_tabs(self, poles: int) -> list[int]:
        """The lowest free spaces above every published one, for a circuit whose
        ``info/spaces`` is not published: one space per pole, one above the other
        in a column, so a two-pole circuit's two span both legs
        (``conventions/tab_legs.py``)."""
        tab = self.first_free_tab
        while True:
            tabs = [tab + 2 * pole for pole in range(poles)]
            if self.assigned_tabs.isdisjoint(tabs):
                self.assigned_tabs.update(tabs)
                return tabs
            tab += 1

    def _circuit(self, device_id: str, d: Device) -> DeviceInstance:
        name = d.value("info/name") or str(d.description.get("name", device_id))
        poles = d.value("breaker/poles")
        pole_count = 1 if poles is None else _pole_count(poles, device_id)
        tabs = _tabs(d.value("info/spaces"))
        if not tabs:
            tabs = self._assign_tabs(pole_count)
            self.note(device_id, "tab-numbers", f"info/spaces not published; using {tabs}")
        md: dict[str, str] = {
            "tab-numbers": ",".join(str(t) for t in tabs),
            "placement": "upstream-of-lugs",
        }
        rating = d.value("breaker/rating")
        if rating is None:
            md["breaker-rating-a"] = "20"
            self.note(device_id, "breaker-rating-a", "not published; using 20")
        else:
            md["breaker-rating-a"] = rating
        if poles is not None:
            md["dipole"] = "true" if pole_count > 1 else "false"
        priority = d.value("load-shed/priority")
        if priority is None:
            priority = "NEVER"
            self.note(device_id, "default-priority", "not published; using NEVER")
        elif priority == "UNKNOWN":
            # No manifest value publishes UNKNOWN except the legacy REST-era
            # priorities, which all do.
            priority = "NICE_TO_HAVE"
            self.note(device_id, "default-priority", "published UNKNOWN; using NICE_TO_HAVE")
        md["default-priority"] = priority
        locked = d.value("switch/relay-controllable") == "false"
        md["relay-behavior"] = "non-controllable" if locked else "controllable"
        # A never-backup circuit publishes OFF_GRID with no $settable, on a relay
        # that is otherwise controllable.
        priority_settable = bool((d.declaration("load-shed/priority") or {}).get("settable"))
        system = _COMMISSIONED_NAMES.get(name)
        if system is not None and locked and priority == "NEVER" and not priority_settable:
            md["commissioned-system"] = system
        elif (
            not locked
            and priority == "OFF_GRID"
            and d.declares("load-shed/priority")
            and not priority_settable
        ):
            md["never-backup"] = "true"
        md.update(self._wire_values(d, _circuit_wire_values))
        md.pop("shared-with-device-ids", None)
        if siblings := self.siblings.get(device_id):
            md["shared-with-device-ids"] = ",".join(self.ids[o] for o in siblings)
        pcs = d.value("pcs/priority")
        if pcs is not None:
            md["pcs-priority"] = _int_str(pcs)
        # Hosted-circuit registers are enclosure-framed: consumption accumulates
        # exported-energy, backfeed accumulates imported-energy.
        if (consumed := self._register(device_id, "meter/exported-energy")) is not None:
            md["initial-consumed-wh"] = consumed
        if (produced := self._register(device_id, "meter/imported-energy")) is not None:
            md["initial-produced-wh"] = produced
        if self.generic_names:
            name = f"Circuit {self.circuit_numbers[device_id]}"
        return DeviceInstance("circuit", self.ids[device_id], self._name(device_id, name), md)

    def _lugs(self, device_id: str, d: Device) -> DeviceInstance:
        direction = (d.value("info/direction") or "").lower()
        if direction not in ("upstream", "downstream"):
            direction = "downstream" if "down" in device_id else "upstream"
            self.note(device_id, "direction", f"not published; using {direction}")
        md = {"direction": direction, **self._wire_values(d, _lugs_wire_values)}
        if d.value("connection/fed-by-device-type") == _TYPE_PREFIX + "distribution-enclosure":
            self.note(
                device_id,
                "fed-by",
                "fed by another distribution enclosure, which a definition cannot express",
            )
        # Feedthrough load is the sum over the circuits placed downstream of the
        # lugs, so a definition carries it only as circuits. A panel's feedthrough
        # is whatever is wired beyond its downstream lugs, which has no breaker and
        # appears in no circuit device, so a definition that reproduces this tree's
        # device set cannot carry it: the replay publishes 0 W here and attributes
        # the shortfall to the grid instead. Noted rather than left to be found by
        # comparing two trees.
        if direction == "downstream" and (active := d.value("meter/active-power")) is not None:
            watts = _finite(active, device_id, "meter/active-power")
            if watts:
                self.note(
                    device_id,
                    "feedthrough",
                    f"the lugs report {watts} W, which a definition cannot express: "
                    "feedthrough is carried only by circuits placed downstream of the lugs",
                )
        return DeviceInstance("lugs", self.ids[device_id], f"{direction.title()} lugs", md)

    def _identity(self, entity_class: str, device_id: str, d: Device) -> dict[str, str]:
        md: dict[str, str] = {}
        for key in ("vendor-name", "model", "part-number", "firmware-version"):
            if (value := d.value(f"info/{key}")) is not None:
                md[key] = value
        serial = self._serial(entity_class, device_id, d.value("info/serial-number"))
        if serial is not None:
            md["serial-number"] = serial
        return md

    def _bess(
        self, device_id: str, d: Device, feeds: dict[str, str]
    ) -> tuple[DeviceInstance, BESSConfig]:
        md = self._identity("bess", device_id, d)
        md.setdefault("vendor-name", "unknown")
        capacity = d.value("info/nameplate-capacity")
        if capacity is None:
            capacity = "13.5"
            self.note(device_id, "nameplate-capacity-kwh", "not published; using 13.5")
        md["nameplate-capacity-kwh"] = capacity
        upstream = any(
            dev.type == "lugs" and dev.value("connection/fed-by-device-id") == device_id
            for dev in self.tree.values()
        )
        if upstream:
            md["relative-position"] = "UPSTREAM"
        elif device_id in feeds:
            md["relative-position"] = "IN_PANEL"
            md["feed"] = feeds[device_id]
        else:
            # The emitter publishes a battery's connection edge only for UPSTREAM
            # or a feed, so IN_PANEL without a feed reproduces "no record".
            md["relative-position"] = "IN_PANEL"
            self.note(
                device_id,
                "relative-position",
                "no lugs or circuit names this battery; written IN_PANEL with no feed",
            )
        if (soe := d.value("soc/soe")) is not None:
            md["initial-soe-kwh"] = soe
        solar = self.uncircuited_solar
        if solar is not None and device_id == solar.battery:
            # A battery takes the solar only where the tree's panel publishes pv.
            assert solar.watts is not None
            md["inverter-type"] = "hybrid"
            self.note(
                device_id,
                "inverter-type",
                f"power-flows/pv reports {solar.watts:.1f} W beyond what the panel's "
                "circuits carry, and nothing else in the tree (no pv device, SOLAR "
                "circuit, or SOLAR or MIXED lugs) could bring solar to it, so it reaches "
                "the panel through this battery; written hybrid, though the panel does not "
                "say whether it is DC-coupled to the battery's inverter or AC-coupled "
                "behind its gateway",
            )
        else:
            self.note(device_id, "inverter-type", "not published; using ac-coupled")
        self.note(
            device_id,
            "bess dispatch",
            "charge/discharge limits and charge mode are not published; using 5000 W "
            "each way, self-consumption",
        )
        soc = d.value("soc/soc")
        config = BESSConfig(
            instance_id=self.ids[device_id],
            nameplate_capacity_kwh=float(capacity),
            max_charge_w=5000.0,
            max_discharge_w=5000.0,
            initial_soc_pct=float(soc) if soc is not None else 50.0,
        )
        name = self._name(device_id, str(d.description.get("name", "Battery")))
        return DeviceInstance("bess", self.ids[device_id], name, md), config

    def _pv(self, device_id: str, d: Device, feeds: dict[str, str]) -> DeviceInstance:
        md = self._identity("pv", device_id, d)
        md.setdefault("vendor-name", "unknown")
        published = d.value("info/nominal-power")
        if _nominal_power_w(d) is not None and published is not None:
            md["nominal-power-w"] = published
        else:
            md["nominal-power-w"] = "5000"
            self.note(
                device_id,
                "nominal-power-w",
                "not published; using 5000"
                if published is None
                else f"{published!r} is not a finite number greater than 0; using 5000",
            )
        md["inverter-type"] = "ac-coupled"
        self.note(device_id, "inverter-type", "not published; using ac-coupled")
        md["relative-position"] = "IN_PANEL"
        if device_id in feeds:
            md["feed"] = feeds[device_id]
        return DeviceInstance(
            "pv",
            self.ids[device_id],
            self._name(device_id, str(d.description.get("name", "PV"))),
            md,
        )

    def _evse(self, device_id: str, d: Device, feeds: dict[str, str]) -> DeviceInstance:
        md = self._identity("evse", device_id, d)
        for key in ("vendor-name", "model", "part-number", "firmware-version"):
            if key not in md:
                md[key] = "unknown"
                self.note(device_id, key, "not published; using unknown")
        md.setdefault("serial-number", self._serial("evse", device_id, device_id) or device_id)
        current = d.value("config/max-charge-current") or d.value("meter/advertised-current")
        if current is None:
            current = "32"
            self.note(device_id, "max-current-a", "not published; using 32")
        md["max-current-a"] = current
        if (user_max := d.value("config/user-max-charge-current")) is not None:
            md["user-max-charge-current-a"] = user_max
        if device_id in feeds:
            md["feed"] = feeds[device_id]
        name = self._name(device_id, str(d.description.get("name", "EV Charger")))
        return DeviceInstance("evse", self.ids[device_id], name, md)

    def _mid(self, device_id: str, d: Device) -> DeviceInstance:
        md = self._identity("mid", device_id, d)
        if (hw := d.value("info/hardware-version")) is not None:
            md["hardware-version"] = hw
        name = self._name(device_id, str(d.description.get("name", "MID")))
        return DeviceInstance("mid", self.ids[device_id], name, md)

    # -- helpers ---------------------------------------------------------

    def _wire_values(self, d: Device, table: Any) -> dict[str, str]:
        """The verbatim commissioning keys, read back from the paths they feed;
        site facts are replaced by placeholders when masking."""
        out: dict[str, str] = {}
        for path, key in table(_EchoKeys()).items():
            if key is None or (value := d.value(path)) is None:
                continue
            if self.mask and key in _SITE_MASKS:
                out[key] = _SITE_MASKS[key]
            else:
                out[key] = _int_str(value) if key.endswith("-a") else value
        return out

    def _put(
        self, md: dict[str, str], device_id: str, key: str, value: str | None, default: str
    ) -> None:
        if value is None:
            md[key] = default
            self.note(device_id, key, f"not published; using {default}")
        else:
            md[key] = value


def _tree_order(tree: Tree, root: str) -> list[str]:
    """``root``'s device tree, breadth-first in each ``children`` order, so a
    rebuilt panel lists its children as the captured one does."""
    order: list[str] = []
    queue = [root]
    while queue:
        device_id = queue.pop(0)
        if device_id in order or device_id not in tree:
            continue
        order.append(device_id)
        queue.extend(tree[device_id].description.get("children", []))
    return order


class _EchoKeys(dict[str, str]):
    """Metadata whose every key reads back as its own name, so a wire-value table
    called on it maps each property path to the metadata key it reads."""

    def get(self, key: str, default: object = None) -> str:
        del default
        return key


def _is_remote_ct(device: Device) -> bool:
    """A circuit device the panel only measures: ``connection/connection-point``
    ``MONITORED`` from release 202645, and before it a circuit with only a meter.
    A ``connection-point`` other than ``BRANCH`` or ``MONITORED`` is a
    ``CaptureError``, since it says neither."""
    if device.type != "circuit":
        return False
    point = device.value("connection/connection-point")
    if point is None:
        return set(device.description.get("nodes", {})) == {"meter"}
    if point not in ("BRANCH", "MONITORED"):
        raise CaptureError(
            f"a circuit publishes connection/connection-point {point!r}, which is neither "
            "BRANCH nor MONITORED"
        )
    return point == "MONITORED"


def _infer_variant(panel: Device) -> Variant:
    if panel.value("info/hardware-version") == "3.0":
        return "span-alpha-test-b2"
    if "span" in (panel.value("info/vendor-name") or "").lower():
        return "span"
    return "reference"


def _tabs(spaces: str | None) -> list[int]:
    return [int(t) for t in (spaces or "").split(",") if t.strip().isdigit()]


def _first_tab(spaces: str | None) -> int:
    tabs = _tabs(spaces)
    return tabs[0] if tabs else 1 << 30


def _int_str(value: str) -> str:
    try:
        return str(int(float(value)))
    except ValueError:
        return value


def _lugs_id(device: Device) -> str:
    direction = (device.value("info/direction") or "upstream").lower()
    return f"lugs-{direction}"


def _nominal_power_w(device: Device) -> float | None:
    """A ``pv`` device's published ``info/nominal-power``, or None where it publishes
    none, or one that is not a finite number greater than zero."""
    raw = device.value("info/nominal-power")
    if raw is None:
        return None
    try:
        power = float(raw)
    except ValueError:
        return None
    return power if math.isfinite(power) and power > 0 else None


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="panel-sim-capture",
        description="Generate a panel-sim definition file from a published panel tree.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--host", help="MQTT broker host (live capture)")
    source.add_argument("--from-snapshot", type=Path, help="a tree-v1 snapshot JSON file")
    parser.add_argument("--port", type=int, default=8883)
    parser.add_argument("--username")
    parser.add_argument("--password")
    parser.add_argument("--no-tls", action="store_true", help="plaintext MQTT")
    parser.add_argument("--cafile", help="CA certificate to verify the broker against")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="connect over TLS without verifying the broker's certificate",
    )
    parser.add_argument("--root", help="the distribution enclosure's device ID, if several")
    parser.add_argument("--timeout", type=float, default=30.0, help="live capture limit, s")
    parser.add_argument("--variant", choices=get_args(Variant))
    parser.add_argument("--no-mask", action="store_true", help="keep serials, IDs and site")
    parser.add_argument(
        "--generic-names", action="store_true", help="name circuits Circuit 1, Circuit 2, ..."
    )
    parser.add_argument("--record", type=int, default=0, help="live samples to record as ticks")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    parser.add_argument("--ticks-output", type=Path, help="where --record writes its ticks")
    parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.record < 0:
        parser.error("--record must not be negative")
    if args.record and (args.from_snapshot is not None or args.ticks_output is None):
        parser.error("--record needs a live capture (--host) and --ticks-output")
    if args.ticks_output is not None and not args.record:
        parser.error("--ticks-output needs --record")
    if args.host is not None and not args.no_tls and not (args.cafile or args.insecure):
        parser.error("over TLS, give --cafile to verify the broker, or --insecure not to")
    if args.username is not None and args.password is None:
        parser.error("--username needs --password")

    mask = not args.no_mask
    try:
        samples: list[tuple[float, Tree]] = []
        if args.from_snapshot is not None:
            raw = json.loads(args.from_snapshot.read_text(encoding="utf-8"))
            tree = tree_from_snapshot(raw)
        else:
            live = capture_live(
                args.host,
                args.port,
                username=args.username,
                password=args.password,
                use_tls=not args.no_tls,
                tls_insecure=args.insecure,
                tls_ca_cert=args.cafile,
                root=args.root,
                timeout_s=args.timeout,
                record=args.record,
                interval_s=args.interval,
            )
            tree, samples = live.tree, live.samples
            if not live.complete:
                print(
                    f"warning: the tree was incomplete after {args.timeout} s; "
                    "the definition may be missing devices",
                    file=sys.stderr,
                )
        definition, notes = definition_from_tree(
            tree,
            variant=args.variant,
            mask=mask,
            root=args.root,
            generic_names=args.generic_names,
        )
        dump_definition(definition, args.output)
        if samples:
            ticks = ticks_from_samples(
                tree, samples, mask=mask, root=args.root, variant=definition.variant
            )
            dump_ticks(ticks, args.ticks_output)
            print(f"wrote {args.ticks_output}: {len(samples)} ticks", file=sys.stderr)
    except (CaptureError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for n in notes:
        print(f"{n.device}: {n.key}: {n.note}", file=sys.stderr)
    print(
        f"wrote {args.output}: {len(definition.manifest.instances)} devices, "
        f"variant {definition.variant}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
