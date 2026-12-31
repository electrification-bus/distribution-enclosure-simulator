"""What a distribution enclosure contributes to the device-tree build.

``ebus_devicekit.build_graph`` walks the mapping and profiles and builds the Homie
tree; these three are the panel-specific answers it asks for, which is why they
live here and are passed in rather than being the library's defaults. A device
that is not a panel supplies its own, or none.
"""

from __future__ import annotations

from ebus_devicekit import DeviceInstance, DeviceManifest, InstanceFormats, InstanceLocks

from ebus_panel_sim.manifest_physics import (
    EVSE_MIN_CHARGE_CURRENT_A,
    main_breaker_rating,
    priority_locked,
    relay_locked,
)

# Capabilities the panel declares only when it hosts a battery.
_BESS_ONLY_CAPABILITIES = frozenset({"shed", "shed-forecast"})


def omitted_root_capabilities(
    manifest: DeviceManifest, root_instance: DeviceInstance
) -> frozenset[str]:
    """The root capabilities this panel does not publish: the shed pair without a
    battery to shed for, and ``breaker`` without a main-breaker rating."""
    omit = frozenset() if manifest.of_class("bess") else _BESS_ONLY_CAPABILITIES
    if main_breaker_rating(root_instance.metadata) is None:
        omit |= {"breaker"}
    return omit


# The properties whose settability is commissioned per circuit rather than
# fixed per capability. Each maps to the commissioning flag that locks it, and
# the two are independent: a circuit may carry either, both or neither.
#
# ``switch/relay`` is settable "when ``relay-controllable``"
# (``capabilities/switch.md``); ``load-shed/priority`` is published with
# ``$settable = !never-backup`` (the eBus schema migration guide), which is a
# lock on the *property*, unrelated to the priority's own value -- ``NEVER`` is
# an ordinary settable value meaning "never shed". A commissioned-system circuit
# locks both.
#
# The two warrants differ in strength. ``capabilities/switch.md`` ties
# ``relay``'s settability to ``relay-controllable`` per circuit. The public
# catalog for ``load-shed`` does not go that far: it declares ``priority``
# settable and allows a publisher to advertise it read-only as
# publisher-level conformance latitude, without saying a publisher may vary
# that per circuit. Only the migration guide makes it per-circuit, so this
# entry rests on the guide, not on ``capabilities/load-shed.md``.
_BASE_INSTANCE_LOCKS: InstanceLocks = {
    ("switch", "relay"): relay_locked,
    ("load-shed", "priority"): priority_locked,
}


def instance_locks(*, priority_locked_by_relay: bool) -> InstanceLocks:
    """The per-instance settability locks this panel publishes.

    The library ships none, so this is the whole table rather than an override of
    one: a lock dropped here publishes a writable property that should be
    read-only, and ``_settable_for`` only ever narrows, so nothing downstream
    would notice.

    ``priority_locked_by_relay`` is the span-alpha-test-b2 rule that a locked
    relay also locks ``load-shed/priority``.
    """
    locks = dict(_BASE_INSTANCE_LOCKS)
    if priority_locked_by_relay:
        locks[("load-shed", "priority")] = lambda md: priority_locked(md) or relay_locked(md)
    return locks


# The properties whose ``$format`` depends on the instance: an EVSE's user
# charge-current ceiling ranges up to that EVSE's commissioned maximum.
INSTANCE_FORMATS: InstanceFormats = {
    ("config", "user-max-charge-current"): lambda md: (
        f"{EVSE_MIN_CHARGE_CURRENT_A}:{int(float(md['max-current-a']))}"
    ),
}
