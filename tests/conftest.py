"""Shared test fixtures.

The simulator publishes through ebus-sdk, whose root ``Device`` owns a real
``ebus_mqtt_client.MqttClient`` (paho under the hood). We test broker-free the
same way ebus-sdk tests itself: patch paho's ``Client`` with a ``MagicMock`` so
the real SDK + MqttClient run but no socket opens. ``rec`` wraps the mock and
exposes the publishes/subscriptions in the ``(topic, payload, qos, retain)``
shape assertions want. Payloads are ``str`` (the SDK's ``coerced_value``) and
QoS is 2 (the eBus convention default), not the pre-migration ``bytes``/QoS-1.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


def effective_retained(published: list[tuple[str, str, int, bool]]) -> dict[str, str]:
    """The retained view a late-joining consumer would see.

    Last non-empty retained payload per topic; an empty retained payload is a
    retraction and removes the topic rather than storing ``""``. Non-retained
    publishes are invisible to a late joiner and do not appear.

    Shared by every recorder rather than reimplemented per transport: two views
    that disagree about what "retained" means would let a test assert against a
    consumer that does not exist.
    """
    out: dict[str, str] = {}
    for topic, data, _qos, retain in published:
        if not retain:
            continue
        if data == "":
            out.pop(topic, None)
        else:
            out[topic] = data
    return out


class PahoRecorder:
    """Read model over the mocked paho client's recorded calls."""

    def __init__(self, paho: MagicMock) -> None:
        self._paho = paho

    @property
    def published(self) -> list[tuple[str, str, int, bool]]:
        """Every publish as (topic, payload, qos, retain), in call order."""
        return [
            (c.args[0], c.args[1], c.args[2], c.args[3]) for c in self._paho.publish.call_args_list
        ]

    @property
    def retained(self) -> dict[str, str]:
        return effective_retained(self.published)

    @property
    def subscribed(self) -> list[str]:
        return [c.args[0] for c in self._paho.subscribe.call_args_list]

    def reset(self) -> None:
        self._paho.publish.reset_mock()
        self._paho.subscribe.reset_mock()


@pytest.fixture(autouse=True)
def mock_paho() -> object:
    """Patch paho so no real MQTT socket opens; is_connected/publish/subscribe
    all report success. Autouse: every test gets a mocked transport.

    CONNACK has to be delivered, not just implied by ``is_connected()``. From
    ebus-mqtt-client 0.8.0 ``MqttClient`` holds every publish issued before the
    link is up and flushes it on connect, so that paho's replay of what it still
    held cannot overwrite the tree the SDK republishes (python-sdk 0.26.0,
    ebus-mqtt-client GH #21). The gate is ``MqttClient._link_ready``, which is
    deliberately distinct from paho's ``is_connected()``: it is set only inside
    the flush, which runs from ``_on_connect``. A ``MagicMock`` stores the
    ``on_connect`` assignment and never calls it, so without this every publish
    stays in the hold and every retained-topic assertion sees nothing.

    ``MqttClient.start()`` calls ``loop_start()``, which in the real client is
    where paho's network thread begins and CONNACK eventually arrives, so that
    is where this fires it: synchronously, with ``rc=0`` and empty flags, so
    ``session_present`` is false and the flush reclaims rather than leaving
    paho to replay.
    """
    # The public path, not ``ebus_mqtt_client.client.mqtt.Client``. That module
    # does ``import paho.mqtt.client as mqtt`` and constructs ``mqtt.Client(...)``,
    # resolving the attribute at call time, so the two name one object and this
    # intercepts identically while depending on nothing of that package's layout.
    with patch("paho.mqtt.client.Client") as mock_cls:
        paho = MagicMock()
        paho.is_connected.return_value = True
        paho.subscribe.return_value = (0, 1)  # (MQTT_ERR_SUCCESS, msg_id)
        paho.publish.return_value = MagicMock(rc=0)  # MQTT_ERR_SUCCESS

        def connack(*_args: object, **_kwargs: object) -> None:
            on_connect = paho.on_connect
            # Only once MqttClient.__init__ has bound its handler; before that
            # the attribute is the mock's own auto-created child.
            if not isinstance(on_connect, MagicMock):
                on_connect(paho, None, {}, 0)

        paho.loop_start.side_effect = connack
        paho.loop_forever.side_effect = connack
        mock_cls.return_value = paho
        yield paho


@pytest.fixture
def rec(mock_paho: MagicMock) -> PahoRecorder:
    """Recorder over the mocked paho client, for wire-level assertions."""
    return PahoRecorder(mock_paho)
