"""A ``/set`` arriving on the wire reaches the handler registered for it.

Every other ``/set`` test in this suite calls the registry handler directly, which
proves the handler works and proves nothing about whether a command published to
``.../set`` ever reaches it. That gap hid a real defect: until ``ebus-sdk``
0.33.0, a transport delivering a ``str`` payload raised ``AttributeError`` inside
the SDK, the callback wrapper swallowed it, and the property never saw the
command. Measured in this tree before the fix, a ``str`` ``/set`` was a silent
no-op while the handler tests stayed green.

These drive the subscription the SDK actually registered, through
``ebus_sdk.testing.RecordingTransport``, so the test reads as the message a
broker would send. No paho, no ``MqttClient`` and no CONNACK: the transport is
injected as ``mqttc``, which is the bring-your-own path README.md documents."""

from __future__ import annotations

from pathlib import Path

import pytest
from ebus_sdk.testing import RecordingTransport

from ebus_panel_sim import Emitter, RelayState, SetterRegistry, load_definition, load_ticks

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def wired() -> tuple[Emitter, RecordingTransport, str]:
    """An emitter publishing through an injected transport, one tick in, with the
    id of a circuit whose ``switch/relay`` is settable."""
    transport = RecordingTransport()
    definition = load_definition(_EXAMPLES / "forty_tab_minimal.yaml")
    emitter = Emitter(definition.manifest, SetterRegistry(), mqttc=transport)
    emitter.start()
    emitter.publish_tick(load_ticks(_EXAMPLES / "forty_tab_minimal.ticks.yaml")[0])
    circuit = next(k[1] for k in emitter._graph.properties if k[2] == "switch/relay")
    return emitter, transport, circuit


def _tick(emitter: Emitter) -> None:
    emitter.publish_tick(load_ticks(_EXAMPLES / "forty_tab_minimal.ticks.yaml")[0])


def test_a_set_delivered_as_bytes_reaches_the_handler_and_is_published(
    wired: tuple[Emitter, RecordingTransport, str],
) -> None:
    """What a broker sends. paho always delivers bytes, so this is the path an
    owned client takes and the one that was never covered here."""
    emitter, transport, circuit = wired
    assert emitter.relays.state(circuit)[0] is RelayState.CLOSED
    transport.deliver(f"ebus/5/{circuit}/switch/relay/set", b"OPEN")
    assert emitter.relays.state(circuit)[0] is RelayState.OPEN
    _tick(emitter)
    assert transport.retained[f"ebus/5/{circuit}/switch/relay"] == "OPEN"
    assert transport.retained[f"ebus/5/{circuit}/switch/relay-requester"] == "USER"


def test_a_set_delivered_as_str_reaches_the_handler_too(
    wired: tuple[Emitter, RecordingTransport, str],
) -> None:
    """The regression this file exists for. Before ebus-sdk 0.33.0 this was a
    silent no-op: the SDK called ``.decode`` on the payload, a ``str`` has none,
    and the resulting ``AttributeError`` was logged as
    ``reason=propertySetCallbackException`` and swallowed. A transport is not
    obliged to deliver bytes, so a publisher bringing its own was exposed.

    This reaches past ``deliver()`` deliberately: that method encodes a str to
    bytes first, so a test written through it passes on 0.32.0 as well and proves
    nothing. Verified both ways rather than assumed."""
    emitter, transport, circuit = wired
    topic = f"ebus/5/{circuit}/switch/relay/set"
    # The subscription, not ``deliver()``. ``deliver()`` encodes a str to bytes
    # before handing it on, precisely so a fake cannot produce the defect, so a
    # test going through it passes on 0.32.0 too and guards nothing. Calling the
    # callback the SDK registered is what puts a str in front of the SDK's decode.
    transport.subscriptions[topic](topic, "OPEN", False)
    assert emitter.relays.state(circuit)[0] is RelayState.OPEN


def test_a_retained_set_is_ignored(
    wired: tuple[Emitter, RecordingTransport, str],
) -> None:
    """A retained ``/set`` is a stale command the broker replays at subscribe
    time. Controllers publish ``/set`` non-retained, so honouring one would let a
    command from before a restart reopen a circuit on every reconnect."""
    emitter, transport, circuit = wired
    topic = f"ebus/5/{circuit}/switch/relay/set"
    # Prove the command would otherwise land, so "nothing changed" is not the
    # vacuous pass an unwired callback also gives.
    transport.deliver(topic, b"OPEN")
    assert emitter.relays.state(circuit)[0] is RelayState.OPEN
    transport.deliver(topic, b"CLOSED")
    assert emitter.relays.state(circuit)[0] is RelayState.CLOSED

    transport.deliver(topic, b"OPEN", retain=True)
    assert emitter.relays.state(circuit)[0] is RelayState.CLOSED


def test_a_value_outside_the_format_is_refused_and_changes_nothing(
    wired: tuple[Emitter, RecordingTransport, str],
) -> None:
    """``switch/relay`` is an enum over UNKNOWN, OPEN and CLOSED under this
    variant, not a boolean, so ``false`` is not one of its values. The refusal is
    the SDK's and it is loud, which is the contrast that made the payload-type
    defect worth fixing: a wrong value is reported, a wrong type was not."""
    emitter, transport, circuit = wired
    topic = f"ebus/5/{circuit}/switch/relay/set"
    # Again, establish that this topic is live before asserting a refusal.
    transport.deliver(topic, b"OPEN")
    assert emitter.relays.state(circuit)[0] is RelayState.OPEN
    _tick(emitter)

    before = transport.retained[f"ebus/5/{circuit}/switch/relay"]
    assert before == "OPEN"
    transport.deliver(topic, b"false")
    assert emitter.relays.state(circuit)[0] is RelayState.OPEN
    _tick(emitter)
    assert transport.retained[f"ebus/5/{circuit}/switch/relay"] == before
