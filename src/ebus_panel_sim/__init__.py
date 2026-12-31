"""ebus-panel-sim — Homie 5 wire publisher with a native-device runtime.

Architecture (v0.3.0):

- **Wire layer**: the graph builder, the diff-only publisher, the /set setter fan-in
  and the property-bag diff cache are ``ebus-devicekit``'s, shared with other eBus
  publishers. What stays in ``wire/`` is this enclosure's half: the vendored Homie 5
  profiles, mapping descriptors and spec catalogs, the snapshot-to-bag translator and
  its resolver table, and the panel's inputs to the graph build. ebus-sdk owns
  $description/$state/LWT/encoding beneath both.
- **Native devices** (``native_devices/``): emitter-resident, configured-and-self-driving
  device runtimes (BESS dispatch, load shedding).
- **Manifest physics** (``manifest_physics.py``): typed accessor over
  ``DeviceInstance.metadata`` for physics-relevant fields (voltage, breaker rating,
  tabs/legs, placement, default priority, relay behaviour).
- **Tick pipeline** (``relay_resolver.py`` + ``energy_integrator.py`` + ``panel_meter.py``
  + ``conventions/tab_legs.py``): per-tick state machinery the emitter uses to
  resolve circuit relay state, integrate energy, derive per-leg currents, and
  aggregate panel-level fields.

Publisher contract (v0.3.0): build a ``DeviceManifest`` once at startup, then call
``Emitter.publish_tick(TickInputs)`` each tick with signed circuit/EVSE powers,
``current_time``, and ``grid_online``. The emitter does the rest."""

from ebus_devicekit import DeviceInstance, DeviceManifest, SetterHandler, SetterRegistry

from ebus_panel_sim.capture import CaptureNote, Device, Tree
from ebus_panel_sim.conventions.tab_legs import Leg, legs_for_tabs
from ebus_panel_sim.definition import (
    PanelDefinition,
    dump_definition,
    dump_ticks,
    load_definition,
    load_ticks,
)
from ebus_panel_sim.emitter import ASSERTION_CLEAR_AFTER_S, Emitter
from ebus_panel_sim.exceptions import (
    EmitterError,
    EmitterStateError,
    ManifestValidationError,
    MissingSetterError,
    ProfileValidationError,
    RuntimeSpecValidationError,
    UnknownReferenceCaptureError,
)
from ebus_panel_sim.manifest_physics import (
    BessPhysics,
    CircuitPhysics,
    EvsePhysics,
    InverterType,
    LugsPhysics,
    ManifestPhysicsView,
    MidPhysics,
    PanelPhysics,
    PvPhysics,
)
from ebus_panel_sim.native_devices import (
    BESSConfig,
    BESSDevice,
    ChargeMode,
    DispatchState,
    LoadSheddingConfig,
    LoadSheddingDevice,
    NativeDevice,
    NativeTickContext,
)
from ebus_panel_sim.reference_captures import (
    ReferenceCapture,
    load_reference_capture,
    reference_capture_names,
)
from ebus_panel_sim.relay_resolver import RelayRequester, RelayResolver, RelayState
from ebus_panel_sim.snapshot import (
    EbusBatterySnapshot,
    EbusCircuitSnapshot,
    EbusEvseSnapshot,
    EbusLugsSnapshot,
    EbusMidSnapshot,
    EbusPanelDoor,
    EbusPanelInfo,
    EbusPanelMeter,
    EbusPanelPcs,
    EbusPanelPowerFlows,
    EbusPanelShed,
    EbusPanelShedForecast,
    EbusPanelSnapshot,
    EbusPanelStatus,
    EbusPvSnapshot,
    EbusRemoteCtSnapshot,
)
from ebus_panel_sim.tick_inputs import (
    BESSCommunication,
    CloudConnection,
    DoorState,
    PanelEnvelopeTick,
    TickInputs,
)

# `Emitter(mqttc=...)` is public API typed with this, so the name has to be
# nameable from here. Without it a downstream annotating what it passes must
# import from `ebus_sdk` directly, which is exactly the coupling the wire seam
# exists to spare it.
from ebus_panel_sim.wire._sdk_seam import MqttDeviceTransport
from ebus_panel_sim.wire.profile_loader import Variant

# Single source of truth for the distribution version: pyproject reads it from here
# via `[tool.hatch.version]`, and publish.yml refuses to release when the git tag
# disagrees. Bump it in this one place. Note this is the PACKAGE version and is
# distinct from the publisher-contract version the docstrings above refer to.
__version__ = "0.12.0"

__all__ = [
    "ASSERTION_CLEAR_AFTER_S",
    "BESSCommunication",
    "BESSConfig",
    "BESSDevice",
    "BessPhysics",
    "CaptureNote",
    "ChargeMode",
    "CircuitPhysics",
    "CloudConnection",
    "Device",
    "DeviceInstance",
    "DeviceManifest",
    "DispatchState",
    "DoorState",
    "EbusBatterySnapshot",
    "EbusCircuitSnapshot",
    "EbusEvseSnapshot",
    "EbusLugsSnapshot",
    "EbusMidSnapshot",
    "EbusPanelDoor",
    "EbusPanelInfo",
    "EbusPanelMeter",
    "EbusPanelPcs",
    "EbusPanelPowerFlows",
    "EbusPanelShed",
    "EbusPanelShedForecast",
    "EbusPanelSnapshot",
    "EbusPanelStatus",
    "EbusPvSnapshot",
    "EbusRemoteCtSnapshot",
    "Emitter",
    "EmitterError",
    "EmitterStateError",
    "EvsePhysics",
    "InverterType",
    "Leg",
    "LoadSheddingConfig",
    "LoadSheddingDevice",
    "LugsPhysics",
    "ManifestPhysicsView",
    "ManifestValidationError",
    "MidPhysics",
    "MissingSetterError",
    "MqttDeviceTransport",
    "NativeDevice",
    "NativeTickContext",
    "PanelDefinition",
    "PanelEnvelopeTick",
    "PanelPhysics",
    "ProfileValidationError",
    "PvPhysics",
    "ReferenceCapture",
    "RelayRequester",
    "RelayResolver",
    "RelayState",
    "RuntimeSpecValidationError",
    "SetterHandler",
    "SetterRegistry",
    "TickInputs",
    "Tree",
    "UnknownReferenceCaptureError",
    "Variant",
    "__version__",
    "dump_definition",
    "dump_ticks",
    "legs_for_tabs",
    "load_definition",
    "load_reference_capture",
    "load_ticks",
    "reference_capture_names",
]
