"""``TickInputs`` — the v0.3.0 publisher/emitter per-tick contract.

The publisher's job each tick is reduced to: collect the signed power for each
known circuit (and EVSE) from the modelled world, fill in a small panel
envelope, and call ``Emitter.publish_tick(tick_inputs)``. The emitter does the
rest: BESS dispatch, load shedding, relay state resolution, energy integration,
per-leg currents, panel meter aggregation, and Homie-diff publication.

Sign convention for circuit / EVSE powers:
    power_w > 0  → consume (load)
    power_w < 0  → produce (PV / V2G)
    power_w == 0 → idle

The emitter does NOT consult ``power_w`` to discover what kind of device an
instance is; it learns that from the manifest's ``entity_class``. The sign
purely tells direction within that class."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, TypeAlias

BESSCommunication: TypeAlias = Literal["OK", "DEGRADED", "LOST", "UNKNOWN"]
"""Health of the panel's link to a battery: the ``status`` catalog's
``communication-state`` values."""

DoorState: TypeAlias = Literal["UNKNOWN", "OPEN", "CLOSED"]
"""Whether the panel's door is open: the ``door`` catalog's ``state`` values."""

CloudConnection: TypeAlias = Literal["UNKNOWN", "UNCONNECTED", "CONNECTED"]
"""Whether the panel reaches its vendor cloud: the ``status`` catalog's
``cloud-connection`` values. Note ``UNCONNECTED``, which is the catalog's word;
``DISCONNECTED`` is not one of them."""


@dataclass(slots=True)
class PanelEnvelopeTick:
    """Publisher-supplied panel envelope facts that aren't derivable from
    circuit-level state. Most have sensible defaults; the publisher overrides
    only what its model represents."""

    door_state: DoorState = "CLOSED"
    proximity_proven: bool = True
    eth0_link: bool = True
    wlan_link: bool = True
    wwan_link: bool = False
    uptime_s: int = 0
    # Free text, and deliberately unconstrained: an SSID is whatever the network
    # is called, not a value from a catalog format. The two enum fields either
    # side of it are constrained because their properties declare a format.
    wifi_ssid: str | None = None
    cloud_connection: CloudConnection = "CONNECTED"


@dataclass(slots=True)
class TickInputs:
    """Single-tick driving signal handed to ``Emitter.publish_tick``.

    Fields:
        current_time:   UNIX epoch seconds. Used for ``dt`` by EnergyIntegrator
                        and by the BESS state of energy, to time the clearing of
                        an islanding assertion, and by per-property update
                        timestamps. The BESS dispatch decision receives it and
                        does not consult it: hour-of-day windows are not
                        modelled, so ``BESSConfig.charge_hours`` and
                        ``discharge_hours`` are inert. The publisher is
                        responsible for picking a clock (real-time vs sim-time);
                        the emitter only requires monotonic-ish progression.
        grid_online:    Whether the utility grid is electrically connected. False
                        triggers BESS islanding behaviour, opens the main relay,
                        zeros published grid power, and may activate load
                        shedding.
        circuits:       Mapping of circuit ``instance_id`` → signed instant
                        power in watts. Every circuit in the manifest should
                        appear; missing entries are treated as 0 W. Circuits that
                        share a breaker's meter (``shared-with-device-ids``, where
                        the variant publishes it) each take their own load: the
                        meter they all publish reads the sum.
        evse:           Mapping of EVSE ``instance_id`` → signed instant power
                        in watts. Status (``CHARGING``/``AVAILABLE``) is
                        derived from this signal in the emitter.
        envelope:       Panel envelope facts; defaults are sensible for most
                        publishers.
        bess_communication:
                        Mapping of configured BESS ``instance_id`` → health of
                        the panel's link to that battery. A battery left out is
                        ``OK``. Published as the battery's
                        ``status/communication-state`` and on the connection
                        status of the circuit or lugs that connects it, and it
                        decides whether the panel accepts an
                        ``asserted-islanding-state`` write. An id that is not a
                        configured BESS, or a value outside
                        ``BESSCommunication``, raises ``EmitterStateError``.
        bess_pv:        Mapping of a configured BESS ``instance_id`` whose
                        manifest gives ``inverter-type: hybrid`` → the power its
                        inverter's PV input produces, in watts: positive while
                        producing (the PV's own frame), negative for a standby
                        draw. Solar DC-coupled into a battery's inverter reaches
                        the panel through the battery, never through a circuit,
                        so no circuit's power carries it. It is published in
                        ``power-flows/pv``, offered to the battery's dispatch as
                        solar, and leaves the battery's AC terminals with its
                        dispatch, which is how the grid sees it. Off grid the
                        battery only discharges and the emitter curtails
                        nothing, so there the four flows balance only while the
                        solar is no more than the load and the battery covers
                        the rest; curtailing any surplus is the publisher's, as
                        generating it is. A battery left out produces 0 W. An
                        id that is not such a BESS, or a value that is not a
                        finite number, raises ``EmitterStateError``.
        pv:             Mapping of a ``pv`` instance whose manifest gives no
                        ``feed`` → the power it produces, in watts: positive
                        while producing (the PV's own frame), negative for a
                        standby draw. A ``pv`` instance with no ``feed`` is
                        taken to join the site upstream of the main lugs,
                        whatever its ``relative-position`` or
                        ``inverter-type``, as AC-coupled solar behind a battery
                        gateway does: that is the one place in this model that
                        is neither a circuit nor the downstream lugs, which
                        carry only downstream-of-lugs circuits. So no circuit's
                        power carries its production and no relay gates it.
                        It is published in ``power-flows/pv`` and offered to
                        the battery's dispatch as solar, and the grid is the
                        upstream lugs less the batteries' dispatch, any hybrid
                        battery's PV (``bess_pv``) and this production; the
                        lugs, the circuits and ``site`` are unchanged, and the
                        device itself still publishes only its ``info``. Off
                        grid the battery only discharges and the emitter
                        curtails nothing, so there the four flows balance only
                        while the solar is no more than the load and the
                        battery covers the rest; curtailing any surplus is the
                        publisher's, as generating it is. An inverter left out
                        produces 0 W. An id that is not a ``pv`` instance
                        (under ``span-alpha-test-b2``, which rejects ``pv``
                        instances, any id), a ``pv`` instance that a circuit
                        feeds (that circuit's power carries its production),
                        or a value that is not a finite number, raises
                        ``EmitterStateError`` before any state moves."""

    current_time: float
    grid_online: bool
    circuits: dict[str, float]
    evse: dict[str, float] = field(default_factory=dict)
    envelope: PanelEnvelopeTick = field(default_factory=PanelEnvelopeTick)
    bess_communication: dict[str, BESSCommunication] = field(default_factory=dict)
    bess_pv: dict[str, float] = field(default_factory=dict)
    pv: dict[str, float] = field(default_factory=dict)
