"""Teardown semantics: what the retained tree looks like after ``Emitter.stop()``.

Both modes were previously untested. The non-graceful path had documented itself as
"leaving the LWT to fire ``$state=lost``", which cannot happen: a Last Will fires
only on an *unclean* disconnect, and ``MqttClient.stop()`` sends a clean DISCONNECT
(deliberately, so an orderly shutdown is not reported as a crash). Verified against
a real mosquitto broker before this suite existed: a consumer joining after an
ungraceful teardown read the whole tree as ``ready``.

These tests pin the observable outcome, the effective retained ``$state`` a
late-joining consumer sees, rather than the mechanism.
"""

from __future__ import annotations

import inspect
import logging
from unittest.mock import MagicMock, patch

import ebus_sdk
import pytest
from ebus_mqtt_client import MqttClient

from ebus_panel_sim import Emitter, TickInputs
from ebus_panel_sim.emitter import _clear_flush_timeout_s
from ebus_panel_sim.wire.set_router import SetterRegistry

from .conftest import PahoRecorder, effective_retained
from .test_emitter_public_surface import _manifest

# How many times the root's ``$state`` is cleared beyond ``delete()``'s own: the
# emitter's flush re-clears it, and from SDK 0.25.0 ``Device.stop()`` re-clears and
# flushes it too, for the same reason. The emitter's warning counts the tree's
# clears and neither re-clear.
_ROOT_STATE_RECLEARS = 2


def _sdk_stop_flush_timeout_s() -> float:
    """``Device.stop``'s own ``flush_timeout`` default, read off its signature.

    Derived rather than restated: a copy of it here would agree today and never
    detect the SDK changing it, which is the defect class this suite exists to
    catch elsewhere."""
    default = inspect.signature(ebus_sdk.Device.stop).parameters["flush_timeout"].default
    assert isinstance(default, float)
    return default


ROOT_STATE = "ebus/5/p1/$state"


def _started() -> Emitter:
    emitter = Emitter(_manifest(), SetterRegistry())
    emitter.start()
    return emitter


class _QueuedBroker:
    """The mocked paho client as a queue in front of a broker.

    ``PahoRecorder`` records at ``publish()``, which is where a message joins paho's
    outgoing queue, not where it reaches the broker. paho sends that queue in order
    and keeps a QoS 2 message unpublished until its PUBCOMP, so waiting on one
    message returns only once every message queued ahead of it has landed. A clean
    DISCONNECT drops whatever is still queued. This models exactly that, so a test
    can see what a broker holds after a teardown, not what was handed to paho."""

    def __init__(self, paho: MagicMock) -> None:
        self._queued: list[tuple[str, str, int, bool]] = []
        self._landed = 0
        self._delivering = True
        self.flush_timeouts: list[float | None] = []
        paho.publish.side_effect = self._publish
        paho.disconnect.side_effect = self._disconnect

    def _publish(self, topic: str, payload: str, qos: int, retain: bool) -> _MessageInfo:
        self._queued.append((topic, payload, qos, retain))
        return _MessageInfo(self, len(self._queued))

    def _disconnect(self) -> None:
        self._delivering = False

    def wait_through(self, position: int, timeout: float | None) -> None:
        self.flush_timeouts.append(timeout)
        if self._delivering:
            self._landed = max(self._landed, position)

    def has_landed(self, position: int) -> bool:
        return position <= self._landed

    def land_everything_queued(self) -> None:
        """The network catching up, as it does between ticks of a live tree."""
        self._landed = len(self._queued)

    def stall(self) -> None:
        """A broker that has stopped acknowledging: nothing more lands."""
        self._delivering = False

    @property
    def retained(self) -> dict[str, str]:
        return effective_retained(self._queued[: self._landed])


class _MessageInfo:
    """paho's ``MQTTMessageInfo`` for one message in a ``_QueuedBroker``."""

    rc = 0

    def __init__(self, broker: _QueuedBroker, position: int) -> None:
        self._broker = broker
        self._position = position

    def wait_for_publish(self, timeout: float | None = None) -> None:
        self._broker.wait_through(self._position, timeout)

    def is_published(self) -> bool:
        return self._broker.has_landed(self._position)


def _live_tree(mock_paho: MagicMock) -> tuple[Emitter, _QueuedBroker]:
    """A started emitter whose tree and first tick have all reached the broker."""
    broker = _QueuedBroker(mock_paho)
    emitter = _started()
    emitter.publish_tick(TickInputs(current_time=0.0, grid_online=True, circuits={"c1": 200.0}))
    broker.land_everything_queued()
    assert broker.retained, "the tree never reached the broker"
    return emitter, broker


def test_ungraceful_stop_leaves_the_root_lost(rec: PahoRecorder) -> None:
    """A publisher that died must not leave the tree claiming ``ready``."""
    _started().stop(graceful=False)
    assert rec.retained[ROOT_STATE] == "lost"


def test_graceful_stop_leaves_the_root_disconnected(rec: PahoRecorder) -> None:
    """An orderly shutdown is a different signal from a crash, and consumers act
    on the difference: ``disconnected`` is expected, ``lost`` is a fault."""
    _started().stop(graceful=True)
    assert rec.retained[ROOT_STATE] == "disconnected"


def test_the_two_modes_do_not_agree(rec: PahoRecorder) -> None:
    """Guards against a future change collapsing the two teardown modes into one.

    Note this test passed before the fix too, for the wrong reason: ungraceful left
    the root on ``ready``, which does differ from ``disconnected``. The bug was
    never that the modes agreed, it was that one of them lied. The two tests above
    are what pin the actual values; this one only pins that they stay distinct."""
    _started().stop(graceful=False)
    ungraceful = rec.retained[ROOT_STATE]
    rec.reset()
    _started().stop(graceful=True)
    assert ungraceful != rec.retained[ROOT_STATE]


def test_ungraceful_stop_uses_the_sdk_will_descriptor(rec: PahoRecorder) -> None:
    """The synthesised ``lost`` must be byte-identical to what the broker would
    have delivered from the registered will, or the simulation is a fiction."""
    emitter = _started()
    will = emitter._root.will()
    emitter.stop(graceful=False)
    assert rec.retained[will["topic"]] == will["payload"]


def test_ungraceful_stop_publishes_lost_retained(rec: PahoRecorder) -> None:
    """Retained, or a consumer joining after the death sees nothing at all and
    cannot distinguish a dead publisher from one that never existed."""
    _started().stop(graceful=False)
    lost = [(t, d, q, r) for (t, d, q, r) in rec.published if t == ROOT_STATE and d == "lost"]
    assert lost, "no $state=lost publish reached the transport"
    assert all(retain for (_t, _d, _q, retain) in lost)


def test_ungraceful_stop_moves_the_device_state_not_just_the_wire(rec: PahoRecorder) -> None:
    """Publishing `lost` while the Device object still holds `ready` leaves the two
    disagreeing, and anything that re-announces from the object undoes the publish.
    `Device.stop()` sets `_state` for `disconnected`; this must match."""
    emitter = _started()
    emitter.stop(graceful=False)
    assert rec.retained[ROOT_STATE] == "lost"
    assert emitter._root.state().value == "lost"


def test_a_later_refresh_tree_re_announces_lost_not_ready(rec: PahoRecorder) -> None:
    """`refresh_tree()` republishes from the Device's own state, and the SDK asks a
    bring-your-own-transport caller to wire it onto their client's on-connect
    handler. If the ungraceful stop left `_state` on `ready`, that hook would
    resurrect `ready` over the `lost` and restore the very stale-tree bug 0.3.1
    removed."""
    emitter = _started()
    emitter.stop(graceful=False)
    emitter._root.refresh_tree()
    assert rec.retained[ROOT_STATE] == "lost"


def test_ungraceful_stop_publishes_the_root_state_exactly_once(rec: PahoRecorder) -> None:
    """One publish, not two.

    Until this went through the SDK, the owned path published `$state` twice: once
    via `set_state` and again as a deliberate byte-identical duplicate, because
    only a flushed publish is guaranteed to land before the socket closes and
    `set_state` uses the ordinary unflushed path. `Device.declare_lost()` does both
    jobs in one flushed publish, so the duplicate is gone.

    Worth pinning rather than leaving implicit: the duplicate was harmless but
    deliberate, so a future reader seeing one publish might reasonably re-add it.
    """
    emitter = _started()
    rec.reset()
    emitter.stop(graceful=False)
    state_publishes = [p for p in rec.published if p[0] == ROOT_STATE]
    assert len(state_publishes) == 1, f"expected one $state publish, got {state_publishes}"
    _topic, payload, _qos, retain = state_publishes[0]
    assert payload == "lost", f"payload should be the wire string, got {payload!r}"
    assert retain is True
    assert rec.retained[ROOT_STATE] == "lost"


def test_clear_retained_removes_each_device_state_first(rec: PahoRecorder) -> None:
    """Homie 5 removes a device by clearing its ``$state`` before its other topics.
    A controller that sees an empty ``$description`` while the device still has a
    ``$state`` reads it as a malformed description, not a removal."""
    emitter = _started()
    devices = list(emitter._graph.devices)
    assert len(devices) > 1
    rec.reset()
    emitter.stop(clear_retained=True)
    cleared = [t for (t, d, _q, r) in rec.published if d == "" and r]
    for device_id in devices:
        state, description = f"ebus/5/{device_id}/$state", f"ebus/5/{device_id}/$description"
        assert state in cleared and description in cleared, device_id
        assert cleared.index(state) < cleared.index(description), device_id


def test_clear_retained_leaves_nothing_retained(rec: PahoRecorder) -> None:
    """A trailing ``disconnected`` would re-create the root as a ``$state`` with no
    ``$description``."""
    _started().stop(clear_retained=True)
    assert rec.retained == {}


def test_clear_retained_lands_every_clear_before_disconnecting(mock_paho: MagicMock) -> None:
    """The clears go out at QoS 2 through paho's queue, and the teardown closes the
    connection cleanly, which drops whatever is still queued. Unless the stop waits
    for the queue to drain, a broker keeps most of the tree retained on ``ready``."""
    emitter, broker = _live_tree(mock_paho)
    emitter.stop(clear_retained=True)
    mock_paho.disconnect.assert_called_once()
    assert broker.retained == {}


def test_clear_retained_sizes_its_wait_from_the_topics_it_clears(
    mock_paho: MagicMock, rec: PahoRecorder
) -> None:
    """The emitter's flush waits for as many topics as the stop actually clears, its
    own re-clear of the root's ``$state`` included.

    The SDK's ``stop()`` flushes a re-clear of the same topic for the same reason
    from 0.25.0, so a second flush follows at the SDK's own bound. That one is
    redundant while the emitter keeps its flush, which it does only because
    ``stop()`` discards the result and the emitter reports it
    (``test_clear_retained_warns_and_still_stops_when_the_clears_do_not_land``).
    Its bound is read off the SDK's signature rather than restated, so this does
    not become a copy that cannot detect the SDK changing it."""
    emitter, broker = _live_tree(mock_paho)
    rec.reset()
    emitter.stop(clear_retained=True)
    cleared = [t for (t, d, _q, r) in rec.published if d == "" and r]
    assert broker.flush_timeouts == [
        _clear_flush_timeout_s(len(cleared), qos=2),
        _sdk_stop_flush_timeout_s(),
    ]


def test_the_clear_flush_timeout_grows_with_the_tree_and_its_qos() -> None:
    """A full panel on a remote broker must not be cut off at a bound meant for one
    message. paho keeps 20 messages in flight, and each takes ``qos`` round trips,
    budgeted at 250 ms each, on top of the SDK's one-message floor of 1 s."""
    assert _clear_flush_timeout_s(343, qos=2) == 10.0
    for qos in (1, 2):
        assert _clear_flush_timeout_s(21, qos=qos) == _clear_flush_timeout_s(40, qos=qos)
        step = _clear_flush_timeout_s(41, qos=qos) - _clear_flush_timeout_s(40, qos=qos)
        assert step == qos * 0.25
    assert _clear_flush_timeout_s(1, qos=0) == 1.0
    assert _clear_flush_timeout_s(343, qos=0) == 1.0


def test_clear_retained_warns_and_still_stops_when_the_clears_do_not_land(
    mock_paho: MagicMock, rec: PahoRecorder, caplog: pytest.LogCaptureFixture
) -> None:
    """A broker that stops acknowledging must not hang the stop or raise from it:
    the stop says how many of the tree's clears it could not confirm, not counting
    either re-clear of the root's ``$state`` (the emitter's flush and, from SDK
    0.25.0, ``stop()``'s own), and closes the connection anyway."""
    emitter, broker = _live_tree(mock_paho)
    broker.stall()
    rec.reset()
    with caplog.at_level(logging.WARNING, logger="ebus_panel_sim.emitter"):
        emitter.stop(clear_retained=True)
    cleared = [t for (t, d, _q, r) in rec.published if d == "" and r]
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "ebus_panel_sim.emitter" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, caplog.text
    assert (
        f"did not confirm the tree's {len(cleared) - _ROOT_STATE_RECLEARS} retained clears"
        in (warnings[0])
    )
    mock_paho.disconnect.assert_called_once()


def test_clear_retained_never_flushes_an_injected_client_that_is_itself_an_mqtt_client() -> None:
    """The clear path's twin of the ownership test in ``test_byo_transport.py``.

    A caller may inject an ``MqttClient`` they pump on their own event loop with
    ``asyncio_driver``. Flushing it would block on ``wait_for_publish`` the very
    thread that has to send the clears, so the stop would sit out the whole
    timeout and leave the tree retained. Only a client the emitter built is
    flushed or stopped; the caller drains and closes their own."""
    client = MqttClient.from_config({"host": "localhost", "port": 1883}, client_id="caller-owned")
    emitter = Emitter(_manifest(), SetterRegistry(), mqttc=client)
    emitter.start()
    with (
        patch.object(client, "publish_and_flush") as flush,
        patch.object(client, "stop") as stop,
    ):
        emitter.stop(clear_retained=True)
    flush.assert_not_called()
    stop.assert_not_called()
