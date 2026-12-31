"""Emitter-native devices.

A native device is a configured-and-self-driving entity that lives inside the emitter
and computes its per-tick state from its configuration plus per-tick context pushed by
the publisher (simulator). Reflector-class devices (circuits, PV, EVSE, lugs) are
publisher-driven and do not have a corresponding NativeDevice.

Today's native devices: BESS, LoadShedding. MID + PCS are future when the parent-child
schema lands. The list is intentionally small — circuits stay 100% publisher-driven
even when the publisher's view of them is HVAC-shaped or recorder-replayed.
"""

from ebus_panel_sim.native_devices.bess import (
    BESSConfig,
    BESSDevice,
    ChargeMode,
    DispatchState,
)
from ebus_panel_sim.native_devices.load_shedding import LoadSheddingConfig, LoadSheddingDevice
from ebus_panel_sim.native_devices.protocol import NativeDevice, NativeTickContext

__all__ = [
    "BESSConfig",
    "BESSDevice",
    "ChargeMode",
    "DispatchState",
    "LoadSheddingConfig",
    "LoadSheddingDevice",
    "NativeDevice",
    "NativeTickContext",
]
