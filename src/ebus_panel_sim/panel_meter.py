"""Panel-level aggregator. Pure function: takes resolved per-circuit gated powers
+ battery dispatch + grid online + manifest physics, returns the panel-level
fields that go into ``EbusPanelSnapshot``.

Stateless — all integration / accumulation lives in ``EnergyIntegrator``. This
module is just arithmetic over the current tick's inputs.

Two sign frames live on this reading, and they are not the same frame.

METER frame — positive = consumption, negative = production. Every field below
is a reading taken by one meter, about itself:
- Per-circuit ``power_w``: positive = consume, negative = produce (PV/V2G).
- ``battery_w``: positive = discharging (battery → panel), negative = charging.
- ``uncircuited_pv_w``: the PV that reaches the site through no circuit, positive =
  producing, which is the PV's own frame rather than a load's. It is what a
  battery's own (hybrid) inverter takes on its DC side and what a PV inverter no
  circuit feeds produces, which is taken to be upstream of the main lugs. No
  circuit meters it: it joins the site beside the main lugs, as ``battery_w``
  does.
- ``instant_grid_power_w``: positive = importing from grid, negative = exporting.
- ``upstream_active_power_w``: net power through the panel-side upstream lugs,
  before any upstream BESS contribution is removed.
- ``feedthrough_power_w``: net power flowing through the lugs to downstream
  loads (panel-side meter perspective).

NODE frame — positive = power LEAVING the panel node, negative = power ENTERING
it. The four ``power_flow_*`` fields are not four meters; they are the four
terms of one balance at one node, and a balance only closes if every term is
in the same frame. So PV (injecting) is negative, loads (drawing) are positive,
export (leaving) is positive, and a charging battery (drawing) is positive.

The two frames disagree about the same instant, on purpose. A panel exporting
2.5 kW publishes ``lugs-upstream/active-power`` negative and ``power-flows/grid``
positive simultaneously; both are correct, because they answer different
questions. Do not "make them consistent".

The balance is what makes the node frame checkable: hardware's four flows sum to
zero to the last digit it publishes. ``test_power_flows_sum_to_zero`` holds this
emitter to the same identity, which is why ``power_flow_grid`` is derived from
the physics below rather than back-solved from the other three — a residual
would satisfy the test by construction and detect nothing.

Off-grid: when ``grid_online`` is False, ``instant_grid_power_w`` is 0 by
definition (grid is electrically disconnected); battery and PV cover load."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ebus_panel_sim.conventions.tab_legs import Leg

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ebus_panel_sim.manifest_physics import CircuitPhysics, PanelPhysics


# ---------------------------------------------------------------------------
# Per-tick output bundle
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PanelMeterReading:
    """Resolved panel-level values for a single tick."""

    instant_grid_power_w: float
    upstream_active_power_w: float
    feedthrough_power_w: float
    upstream_l1_current_a: float
    upstream_l2_current_a: float
    downstream_l1_current_a: float
    downstream_l2_current_a: float
    line_voltage_v: float
    main_relay_state: str  # "OPEN" | "CLOSED"
    grid_state: str | None  # "ON_GRID" | "OFF_GRID"
    dsm_state: str
    current_run_config: str
    dominant_power_source: str | None  # "GRID" | "BATTERY" | None
    power_flow_pv: float
    power_flow_battery: float
    power_flow_grid: float
    power_flow_site: float


# ---------------------------------------------------------------------------
# Per-circuit derived current — published per circuit, also folded into panel
# upstream/downstream legs.
# ---------------------------------------------------------------------------


def circuit_current_a(power_w: float, dipole: bool, line_voltage_v: float) -> float:
    """Magnitude of current draw. Dipole circuits use line-to-line voltage
    (2 * line_voltage_v); single-tab circuits use line-to-neutral."""
    if line_voltage_v <= 0:
        return 0.0
    voltage = 2 * line_voltage_v if dipole else line_voltage_v
    return abs(power_w) / voltage


def shared_meter_current_a(
    loads: Sequence[tuple[float, tuple[int, ...], bool]], line_voltage_v: float
) -> float:
    """The current one meter reads across the circuits it measures, given each
    circuit's ``(power_w, tabs, dipole)``.

    Each circuit's current lies on its own spaces: a single-pole circuit's on its
    one space, a two-pole circuit's at line-to-line voltage on both of its. The
    currents on a space add with their signs, and the meter reads the larger of its
    spaces, sample by sample, as SPAN publishes a two-pole breaker's meter wherever
    it publishes the shared lists (spanio/SPAN-API-Client-Docs#21). So a tandem in
    one space reads the sum of its circuits' currents, and a quad or tandem-quad
    across two reads the larger leg. A circuit measured alone reads what
    ``circuit_current_a`` gives it."""
    if line_voltage_v <= 0:
        return 0.0
    spaces: dict[int, float] = {}
    for power_w, tabs, dipole in loads:
        current = power_w / (2 * line_voltage_v if dipole else line_voltage_v)
        for tab in tabs:
            spaces[tab] = spaces.get(tab, 0.0) + current
    return max((abs(current) for current in spaces.values()), default=0.0)


# ---------------------------------------------------------------------------
# Panel state strings — derived from grid + battery presence
# ---------------------------------------------------------------------------


_DSM_ON = "DSM_ON_GRID"
_DSM_OFF = "DSM_OFF_GRID"
_RUN_ON = "PANEL_ON_GRID"
_RUN_OFF = "PANEL_OFF_GRID"


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def circuit_solar_w(powers: Mapping[str, float], solar_circuits: frozenset[str] | None) -> float:
    """The solar a panel takes from its circuits, positive while producing.

    ``powers`` are circuit powers in the publisher's sign (positive = consuming).
    With ``solar_circuits`` it is those circuits' powers negated, a standby draw
    included; without it, every circuit producing. ``resolve`` books ``pv`` from
    it, and ``panel-sim-capture`` reads it back out of a published ``pv``."""
    if solar_circuits is None:
        return -sum(p for p in powers.values() if p < 0)
    return -sum(p for cid, p in powers.items() if cid in solar_circuits)


def resolve(
    *,
    panel: PanelPhysics,
    circuits: dict[str, CircuitPhysics],
    gated_powers: dict[str, float],  # circuit_id -> post-relay-gate signed power
    battery_w: float,  # signed; positive = discharging
    grid_online: bool,
    has_battery: bool,
    solar_circuits: frozenset[str] | None = None,
    battery_circuits: frozenset[str] = frozenset(),
    uncircuited_pv_w: float = 0.0,  # positive = producing
) -> PanelMeterReading:
    """Build the panel-level reading from per-circuit gated powers + battery + grid.

    ``solar_circuits`` names the circuits the panel takes solar from by their role
    (eBus connection/feeds-role SOLAR), as r202639 firmware computes the flows:
    ``pv`` is those circuits' readings summed, negative while producing and a
    standby draw included; ``battery`` adds the readings of ``battery_circuits``
    (a STORAGE role, or a battery's own breaker) to the battery's dispatch; and
    ``site`` is every other circuit, which the caller has checked is a load.
    Without it every negative reading counts as solar and every positive one as
    site. The upstream flow is every circuit either way.

    ``uncircuited_pv_w`` is the PV that reaches the site through no circuit: what the
    batteries' own (hybrid) inverters take on their DC side and what PV inverters no
    circuit feeds produce. ``pv`` adds it to the circuits' solar, and since it joins
    the site beside the main lugs rather than through any circuit, the grid is the
    upstream flow less what arrives that way: the dispatch and this PV together."""

    pv_available_w = circuit_solar_w(gated_powers, solar_circuits)
    if solar_circuits is None:
        load_demand_w = sum(p for p in gated_powers.values() if p > 0)
    else:
        load_demand_w = sum(
            p
            for cid, p in gated_powers.items()
            if cid not in solar_circuits and cid not in battery_circuits
        )
    # Node frame: a battery breaker drawing power is the battery charging.
    battery_circuits_w = sum(p for cid, p in gated_powers.items() if cid in battery_circuits)

    upstream_active_w = load_demand_w - pv_available_w + battery_circuits_w

    if grid_online:
        # Upstream lugs see the panel-side net flow. Utility grid flow is on the
        # other side of an upstream BESS, so remove the BESS contribution to get
        # what the utility is actually supplying or absorbing.
        grid_w = _grid_power_from_lugs_and_bess(upstream_active_w, battery_w + uncircuited_pv_w)
        grid_state: str | None = "ON_GRID"
        dsm_state = _DSM_ON
        current_run_config = _RUN_ON
        main_relay_state = "CLOSED"
        line_voltage_v = panel.line_voltage_v
        dominant_power_source: str | None = "GRID"
    else:
        grid_w = 0.0
        grid_state = "OFF_GRID"
        dsm_state = _DSM_OFF
        current_run_config = _RUN_OFF
        main_relay_state = "OPEN"
        line_voltage_v = panel.line_voltage_v if has_battery else 0.0
        dominant_power_source = "BATTERY" if has_battery else None

    # Per-leg upstream current = panel-side current routed through the lugs.
    # With an upstream BESS, this can differ from utility grid current.
    if line_voltage_v > 0:
        upstream_l1_a, upstream_l2_a = _per_leg_current(
            gated_powers,
            circuits,
            line_voltage_v=line_voltage_v,
        )
    else:
        upstream_l1_a = upstream_l2_a = 0.0

    # Feedthrough = signed power across downstream-of-lugs circuits only.
    feedthrough_w = sum(
        p for cid, p in gated_powers.items() if circuits[cid].placement == "downstream-of-lugs"
    )
    if line_voltage_v > 0:
        downstream_l1_a, downstream_l2_a = _per_leg_current(
            {
                cid: p
                for cid, p in gated_powers.items()
                if circuits[cid].placement == "downstream-of-lugs"
            },
            circuits,
            line_voltage_v=line_voltage_v,
        )
    else:
        downstream_l1_a = downstream_l2_a = 0.0

    return PanelMeterReading(
        instant_grid_power_w=grid_w,
        upstream_active_power_w=upstream_active_w if grid_online else 0.0,
        feedthrough_power_w=feedthrough_w,
        upstream_l1_current_a=upstream_l1_a,
        upstream_l2_current_a=upstream_l2_a,
        downstream_l1_current_a=downstream_l1_a,
        downstream_l2_current_a=downstream_l2_a,
        line_voltage_v=line_voltage_v,
        main_relay_state=main_relay_state,
        grid_state=grid_state,
        dsm_state=dsm_state,
        current_run_config=current_run_config,
        dominant_power_source=dominant_power_source,
        # Node frame — see the module docstring. Each of these is the meter-frame
        # quantity above it, restated as "power leaving the panel node", which is
        # what makes the four sum to zero.
        # Without uncircuited PV, pv is the circuits' solar negated, exactly as before
        # (the reference variant writes it as it is, so 0 stays 0). With some, the
        # sum is a float, and `+ 0.0` keeps one that cancels from reading -0.0.
        power_flow_pv=(
            -pv_available_w
            if uncircuited_pv_w == 0
            else -(pv_available_w + uncircuited_pv_w) + 0.0
        ),
        power_flow_battery=battery_circuits_w - battery_w,
        # `+ 0.0` for the same reason: a panel whose lugs and batteries cancel
        # exactly, which a hybrid battery makes routine, would publish -0.0.
        power_flow_grid=-grid_w + 0.0,
        power_flow_site=load_demand_w,
    )


def _grid_power_from_lugs_and_bess(upstream_active_w: float, bess_ac_w: float) -> float:
    """Return utility-side grid power from panel-side lugs and BESS power.

    ``bess_ac_w`` is what reaches the site beside the lugs, positive toward it: the
    batteries' dispatch (positive = discharging, negative = charging) plus the PV
    that joins there, which a hybrid battery's own inverter takes and a PV inverter
    no circuit feeds produces. The BESS and that PV sit upstream of the lugs, so
    whatever they supply the utility does not have to, and whatever the BESS absorbs
    the utility must: one subtraction, in both directions.

    Charging used to be credited only against the PV surplus visible at the lugs, so
    that a charging BESS "never creates extra grid import". That clamp is gone. It
    was a dispatch policy enforced in the wrong module, and it enforced it against
    the one mode that does not want it: with a single battery ``self-consumption``
    charges from ``pv_surplus_w`` alone (``native_devices/bess.py``), so the clamp
    never bound there, while ``backup-only`` deliberately charges from the utility
    -- and the
    clamp silently deleted exactly that import from the reading. The energy did not
    stop arriving; the meter stopped saying where it came from, which is the one
    thing a meter is for. It also put the node balance out by the amount hidden.
    """
    return upstream_active_w - bess_ac_w


def _per_leg_current(
    powers: dict[str, float],
    circuits: dict[str, CircuitPhysics],
    *,
    line_voltage_v: float,
) -> tuple[float, float]:
    """The current a pair of lugs reads on L1 and L2, from the circuits behind them.

    Each circuit's current lies on its legs with its sign, positive while it
    consumes: a single-tab circuit on tab N puts ``power / line_voltage_v`` on
    ``legs_for_tabs((N,))[0]``, and a two-pole circuit puts ``power / (2 *
    line_voltage_v)`` on each leg. A leg's currents add with their signs, so a
    circuit feeding back offsets the loads on its leg, and each leg reads the
    magnitude of its sum: eBus ``current-{a,b}`` is the RMS current on the
    conductor (meter.md), which has no direction."""
    l1_a = 0.0
    l2_a = 0.0
    for cid, power in powers.items():
        cphys = circuits[cid]
        if cphys.dipole:
            i = power / (2 * line_voltage_v)
            # A two-pole circuit spans both legs: the same current on each.
            l1_a += i
            l2_a += i
        elif cphys.legs[0] == Leg.L1:
            l1_a += power / line_voltage_v
        else:
            l2_a += power / line_voltage_v
    return abs(l1_a), abs(l2_a)
