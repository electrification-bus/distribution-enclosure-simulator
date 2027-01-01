"""One ``publish_tick`` publishes one internally consistent frame.

A ``/set`` handler runs on the transport's network thread (``ebus-devicekit``
states this of ``SetterHandler``; measured here as paho's
``paho-mqtt-client-*`` thread) while ``publish_tick`` runs on the publisher's,
so a command can land part-way through a build. Landing between ticks is
ordinary and is what the handlers promise. Landing *inside* one is what these
tests forbid: the frame must not gate power by one relay state and publish
another, and the circuits of one multi-load breaker must not disagree about the
relay they share.

The interleaving is forced rather than raced. A real thread would reproduce it
only under contention: the whole 32-circuit build takes about 0.08 ms against a
5 ms switch interval, so an unsynchronised test would pass while the defect was
present. Each test here applies the override from inside a collaborator the
build calls between the points that used to resolve the relay separately, which
is the same interleaving with none of the flakiness."""

from __future__ import annotations

from typing import Any, Final, Literal

import pytest

from ebus_panel_sim import (
    DeviceManifest,
    Emitter,
    LoadSheddingConfig,
    RelayState,
    SetterRegistry,
    TickInputs,
)

from .conftest import PahoRecorder
from .test_shared_meter import _tandem, _with

_VARIANT: Final[Literal["span-alpha-test-b2"]] = "span-alpha-test-b2"


def _emitter_ticking_with_a_set_mid_build(
    manifest: DeviceManifest,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target: str,
    loads: dict[str, float],
) -> Emitter:
    """Publish one tick during which a ``/set`` opens ``target``'s relay, applied
    from inside ``EnergyIntegrator.state``.

    That call sits in step 6's per-circuit loop, after step 4 has gated power and
    between the circuits step 6 builds, so an override applied from it lands in
    the middle of the build exactly as a network-thread ``/set`` would. It fires
    once, on the first circuit, so later circuits in the same build see it and
    earlier ones do not."""
    emitter = Emitter(manifest, SetterRegistry(), variant=_VARIANT)
    emitter.start()
    integrator = emitter._energy
    original = integrator.state
    fired = False

    def state_then_set(instance_id: str) -> Any:
        nonlocal fired
        result = original(instance_id)
        if not fired:
            fired = True
            emitter.relays.set_user_override(target, RelayState.OPEN)
        return result

    monkeypatch.setattr(integrator, "state", state_then_set)
    emitter.publish_tick(TickInputs(current_time=0.0, grid_online=True, circuits=loads))
    assert fired, "the injection point was never reached; the build no longer calls it"
    return emitter


def test_every_circuit_of_a_shared_breaker_agrees_within_one_frame(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect this exists for. Resolving the relay once per *circuit* still
    lets a ``/set`` land between two circuits of one breaker, publishing a single
    physical relay as OPEN for one of its circuits and CLOSED for the other."""
    _emitter_ticking_with_a_set_mid_build(
        _tandem(),
        monkeypatch,
        target="hall",
        loads={"hall": 500.0, "porch": 500.0, "other": 500.0},
    )
    hall = rec.retained["ebus/5/hall/switch/relay"]
    porch = rec.retained["ebus/5/porch/switch/relay"]
    assert hall == porch, (
        f"one relay published as {hall} for hall and {porch} for porch; the tandem's "
        "circuits share a relay and cannot disagree about it"
    )
    assert (
        rec.retained["ebus/5/hall/switch/relay-requester"]
        == rec.retained["ebus/5/porch/switch/relay-requester"]
    )


def test_a_frame_does_not_gate_power_by_one_relay_state_and_publish_another(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A circuit published OPEN must read no power in the same frame, and one
    published CLOSED must read its load. The mirror case is the common one: a
    frame that gates to 0 W and still publishes CLOSED."""
    _emitter_ticking_with_a_set_mid_build(
        _tandem(),
        monkeypatch,
        target="other",
        loads={"hall": 500.0, "porch": 500.0, "other": 500.0},
    )
    relay = rec.retained["ebus/5/other/switch/relay"]
    power = rec.retained["ebus/5/other/meter/active-power"]
    if relay == "OPEN":
        assert power == "0.0", f"published OPEN while still reading {power} W"
    else:
        assert power == "-500.0", f"published {relay} while reading {power} W"


def test_a_set_landing_mid_build_takes_effect_on_the_next_tick(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferring the command is the point, not dropping it: the override is still
    applied, and the tick after the one it landed in publishes it in full."""
    emitter = _emitter_ticking_with_a_set_mid_build(
        _tandem(),
        monkeypatch,
        target="hall",
        loads={"hall": 500.0, "porch": 500.0, "other": 500.0},
    )
    emitter.publish_tick(
        TickInputs(
            current_time=1.0,
            grid_online=True,
            circuits={"hall": 500.0, "porch": 500.0, "other": 500.0},
        )
    )
    for cid in ("hall", "porch"):
        assert rec.retained[f"ebus/5/{cid}/switch/relay"] == "OPEN", cid
        assert rec.retained[f"ebus/5/{cid}/switch/relay-requester"] == "USER", cid
    assert rec.retained["ebus/5/hall/meter/active-power"] == "0.0"


def test_the_relay_is_resolved_once_per_relay_not_once_per_circuit(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Collapsing step 4 and step 6 onto one resolution is not enough on its own;
    what the single resolution is *keyed by* decides whether a tandem can split.
    Keyed by circuit, the shared relay is asked once per circuit and a ``/set``
    landing between the two is published by the second and not the first. Keyed by
    relay, as here, it is asked once and the answer fanned out to the breaker's
    members, so the interleaving has nowhere to land.

    This fires the override from inside the first resolution of the build, which
    is the one place a circuit-keyed resolution is still exposed. Verified against
    all three shapes: resolving twice fails the two tests above, a circuit-keyed
    single resolution fails this one, and a relay-keyed one passes all four. A
    real setter thread produced 1369 such splits in 200,000 iterations against a
    circuit-keyed resolution and none against a relay-keyed one, so the
    interleaving is real and this test is its deterministic form."""
    emitter = Emitter(_tandem(), SetterRegistry(), variant=_VARIANT)
    emitter.start()
    resolver = emitter.relays
    original = resolver.state
    fired = False

    def state_then_set(instance_id: str) -> Any:
        nonlocal fired
        result = original(instance_id)
        if not fired:
            fired = True
            # Opens the relay the tandem shares, from inside the first resolution
            # of this build.
            resolver.set_user_override("porch", RelayState.OPEN)
        return result

    monkeypatch.setattr(resolver, "state", state_then_set)
    emitter.publish_tick(
        TickInputs(
            current_time=0.0,
            grid_online=True,
            circuits={"hall": 500.0, "porch": 500.0, "other": 500.0},
        )
    )
    assert fired
    hall = rec.retained["ebus/5/hall/switch/relay"]
    porch = rec.retained["ebus/5/porch/switch/relay"]
    assert hall == porch, (
        f"one relay published as {hall} for hall and {porch} for porch; resolving "
        "per circuit asks the shared relay once per circuit, so a /set between the "
        "two is published by the second and not the first"
    )


def test_every_circuit_of_a_shared_breaker_agrees_on_its_priority(
    rec: PahoRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same question for ``load-shed/priority``. The override is keyed by the
    breaker, so reading it once per circuit let a ``/set`` land between two
    circuits of one breaker and publish different priorities for a policy they
    share. Reproduces the reported case: off grid, both circuits ``OFF_GRID`` and
    shed, a ``/set`` to ``NEVER`` mid-build published ``hall`` as ``OFF_GRID`` and
    ``porch`` as ``NEVER``, both ``OPEN`` with ``LOAD_SHED``.

    The circuits' manifest *defaults* may legitimately differ, since a default is
    a circuit's own; only the override is shared, so only the override is read
    once and fanned out."""
    manifest = _with(
        _with(_tandem(), "hall", **{"default-priority": "OFF_GRID"}),
        "porch",
        **{"default-priority": "OFF_GRID"},
    )
    emitter = Emitter(
        manifest,
        SetterRegistry(),
        variant=_VARIANT,
        load_shedding_config=LoadSheddingConfig(soc_threshold_pct=20.0),
    )
    emitter.start()
    fired = False

    class _SetsOnFirstRead(dict[str, str]):
        """Applies the override from inside the build's first read of this map,
        which is where a network-thread ``/set`` would land."""

        def get(self, key: str, default: Any = None) -> Any:
            nonlocal fired
            result = super().get(key, default)
            if not fired:
                fired = True
                self["hall"] = "NEVER"
            return result

    monkeypatch.setattr(emitter, "_priority_overrides", _SetsOnFirstRead())
    emitter.publish_tick(
        TickInputs(
            current_time=0.0,
            grid_online=False,
            circuits={"hall": 500.0, "porch": 500.0, "other": 500.0},
        )
    )
    assert fired, "the injection point was never reached"
    hall = rec.retained["ebus/5/hall/load-shed/priority"]
    porch = rec.retained["ebus/5/porch/load-shed/priority"]
    assert hall == porch, (
        f"one breaker published priority {hall} for hall and {porch} for porch; the "
        "override is keyed by the breaker and cannot differ between its circuits"
    )
