# ebus-panel-sim design

Internals of the emitter. For what it is and how to run/configure it, see [README.md](README.md).

## The per-tick pipeline

The publisher builds a `DeviceManifest` (identity plus physics keys per device) at startup and hands it to `Emitter` together with a `SetterRegistry`, an `mqtt_cfg` (the broker coordinates ebus-sdk connects with), zero or more `BESSConfig`s, and an optional `LoadSheddingConfig`. Each tick the publisher builds a `TickInputs` (signed power per circuit, current time, grid-online flag, panel envelope, and optionally the health of the panel's link to each battery, the PV a battery's own inverter takes and the production of PV inverters no circuit feeds) and calls `emitter.publish_tick(tick_inputs)`. Inside, the emitter:

1. Resolves BESS dispatch (charge/discharge/idle) for every native BESS.
2. Decides load-shedding (which circuits open when off-grid).
3. Applies relay-state precedence and gates per-circuit power.
4. Integrates energy per circuit/EVSE via `EnergyIntegrator`.
5. Computes per-leg currents and panel meter aggregates via `PanelMeter`.
6. Assembles an `EbusPanelSnapshot` and publishes the Homie diff to MQTT (only changed properties are retransmitted).

## Wire model

The enclosure is a Homie root device (`energy.ebus.device.distribution-enclosure`); every circuit, lugs pair, and integrated DER (BESS, PV, EVSE, MID) is a separate child Homie device with `root` and `parent` back-references to the enclosure. Each device's properties are grouped into capability-typed nodes (`info`, `meter`, `switch`, `breaker`, `load-shed`, `pcs`, `connection`, `status`, `door`, `soc`, `shed`, `shed-forecast`, `grid`, `config`, `power-flows`), whose node `$type` is `energy.ebus.capability.<capability>`. A child device therefore publishes under its own topic root, for example `ebus/5/<circuit-id>/switch/relay` and `ebus/5/<bess-id>-mid/grid/islanding-state`.

Placement is declarative. Each `wire/mapping/*.yaml` descriptor says whether its device class is the `root-device` or a `child-of-parent`; `ebus_devicekit`'s `build_graph` walks the manifest, mappings, and profiles to build the SDK device graph, taking this panel's settability locks, instance formats and omitted root capabilities from `wire/graph_inputs.py`, and the SDK's `Device` owns the `$state` cascade: it wraps each device's node/property build in a `state_transition()` that coalesces the description republish into a single `init` then `ready` cycle, while `Emitter.start()`/`stop()` drive connect and disconnect. A graceful `stop()` publishes only the root's `$state=disconnected` (by Homie's effective-state rule that covers every child); `stop(graceful=False)` publishes the root's `$state=lost` itself, because the registered LWT cannot deliver it (a will fires only on an *unclean* disconnect, and every teardown path here closes cleanly, deliberately, so an orderly shutdown is not reported as a crash); retained topics are cleared only when `stop(clear_retained=True)` is passed, which is graceful-only, since a publisher that died clears nothing. The vendored `wire/profiles/*.json` are the schema (capabilities, properties, datatypes, units, `$format`, settability); `bag_builder` maps each profile-declared property to a snapshot accessor and fails loud at construction if any declared property has no source.

That description assumes the emitter owns the connection. With an injected transport (`Emitter(mqttc=...)`) the same teardown still moves the root to `$state=lost` and publishes it, but three things move to the caller, because the emitter never starts or stops a client it did not build. The LWT is registered by the caller before they connect (`Emitter.lwt_settings(manifest)` answers it without an instance, since the will rides the CONNECT packet); the on-(re)connect whole-tree republish is wired by the caller (`Emitter.republish_tree`), the SDK registering its own only inside `connect_broker()`, below the `if self.mqttc` early return an injected client always takes; and the ungraceful `lost` is *queued* on the caller's loop rather than flushed, since flushing would block the thread running `loop_write`, so the caller must let the loop turn before closing the client. Absent the first, the tree has no will and an unclean death leaves consumers on a stale retained `ready`; absent the second, a broker that loses its retained store never gets the tree back.

### Firmware-keyed conventions

SPAN changed two conventions in release 202639, and the span variant publishes whichever side the panel's own `firmware-version` names, so one emitter can stand in for a panel on either. `ebus_panel_sim.firmware.release_build` reads the release out of the string: the first `/`-separated segment that is exactly `r` plus six digits (`spanos2/r202633/02` is 202633); anything else, such as the examples' `example/v0.1.0`, names none. `PanelPhysics.release_build` exposes it, and the emitter turns it and the variant into a `FirmwareConventions` once, at construction:

| | span variant, release before 202639 | span variant from release 202639 or naming no release; `span-alpha-test-b2` on any firmware | reference variant, any firmware |
|---|---|---|---|
| BESS `meter/active-power` | the panel's frame, equal to `power-flows/battery` (positive while charging) | the battery's own frame, as `devices/bess.md` defines it (positive while discharging) | the battery's own frame |
| EVSE `config/user-max-charge-current` | `max-current-a` until a user sets it | unpublished until a user sets it | not declared (only the span overlay declares it) |

The snapshot is device-frame either way: `EbusBatterySnapshot.active_power_w` is positive while discharging, and only `bag_builder`'s resolver for the BESS meter changes. A `/set` on the user limit is clamped the same way on both sides, and `$format` stays `6:<max-current-a>`. Only the span variant is firmware-keyed for these conventions: `span-alpha-test-b2` always publishes the current ones, and the reference variant always publishes the specification's BESS frame, whatever firmware either reports. A consumer is tested across the change by restarting the emitter on a definition reporting the other firmware.

From release 202645, `span-alpha-test-b2` also declares `connection/connection-point` (`BRANCH` on a branch circuit, `MONITORED` on the `remote-ct`, whose `connection` node holds only that property). It is a profile overlay, `wire/profiles/span-alpha-test-b2-r202645/`, which `load_profiles` merges after the variant's own when `ebus_panel_sim.firmware.release_overlays` names it for the panel's release.

Every variant declares `connection/count` on every circuit and lugs device but a `remote-ct`, from the base profiles, on any firmware, and publishes it only where a definition commissions `count`, verbatim like the other commissioning facts.

## Native devices

Two device classes are not pure publishers: their behaviour runs inside the emitter.

### BESS (`ebus_panel_sim.native_devices.bess`)

Owns the dispatch decision, SOC/SOE accumulation, mode behaviour (self-consumption / backup-only), and the backup-reserve floor. (The `charge_hours` / `discharge_hours` config fields exist but are inert: the dispatch logic never reads them, and hour-of-day / TOU windows are explicitly not modelled.) Instantiated when `Emitter` is constructed with `bess_configs`, a tuple of `BESSConfig` (default empty). One `BESSDevice` is created per config, keyed by `BESSConfig.instance_id`; duplicate instance IDs raise `EmitterStateError`.

Per-tick inputs (from `TickInputs`): `current_time` (received but not consulted by the current dispatch logic; hour-of-day windows are not modelled), `grid_online` (when false the BESS discharges to meet `load_demand - pv_available`), and the derived `load_demand_w` (sum of positive circuit powers) and `pv_available_w` (magnitude of the negative circuit powers, plus the PV hybrid batteries' own inverters take, `TickInputs.bess_pv`, and the production of PV inverters no circuit feeds, `TickInputs.pv`).

Per-tick outputs (into `snapshot.battery`): `soe_percentage`, `soe_kwh`, and `active_power_w` (positive = discharging, negative = charging). That is the battery's own charge and discharge: neither a hybrid battery's inverter PV nor the production of PV inverters no circuit feeds is in it. The panel meter adds that PV to `power-flows/pv` and, with the dispatch, to what the battery's AC terminals deliver. It adds the production of PV inverters no circuit feeds, which are taken to join the site upstream of the main lugs, to `power-flows/pv` too, and derives the grid from the upstream lugs less what the battery's AC terminals deliver and that production.

Link health is not the battery's own state but the panel's view of it, so the publisher supplies it per tick in `TickInputs.bess_communication` (`OK`, `DEGRADED`, `LOST` or `UNKNOWN`; a battery left out is `OK`) and dispatch does not consult it. It lands in `communication` and `connected` on the battery snapshot, is published as the battery's `status/communication-state`, and sets the connection status of the circuit or lugs that connects the battery. The span variants (`span`, `span-alpha-test-b2`) report only `OK` or `LOST` there, mapping `DEGRADED` and `UNKNOWN` to `LOST`, as a SPAN panel does while its `$description` still declares the catalog's `OK,LOST,DEGRADED`; the reference variant publishes `DEGRADED` as is and maps only `UNKNOWN`, which no connection catalog declares.

Mid-run config changes: `emitter.update_bess_config(new_config)` swaps the `BESSConfig` reference while SOC/SOE state persists (the path for dashboard edits to mode and max charge/discharge rates; the charge/discharge hour-window fields are carried but not yet applied by the dispatch logic). Persistence across restart: call `emitter.seed_bess_soe(instance_id, soe_kwh)` between `__init__` and `start()`, or declare `initial-soe-kwh` in the manifest. Subclassing `BESSDevice` is supported for vendor-variant behaviour without a plugin framework.

### Load shedding (`ebus_panel_sim.native_devices.load_shedding`)

When the grid is offline the policy returns the circuit instance-ids whose priority is `OFF_GRID`, plus those with `SOC_THRESHOLD` priority once the live SOC falls below `soc_threshold_pct`. The emitter writes that decision into the `RelayResolver` shed map; final relay state is then resolved by the precedence rules below. Mid-run config: `emitter.update_load_shedding_config(new_config)`.

## Settable properties (`/set`)

`/set` commands arrive on the child device's settable-property topics (for example `ebus/5/<circuit-id>/switch/relay/set`) and are dispatched through the `SetterRegistry`. The emitter installs internal default handlers for the settable properties when the publisher has not supplied one; publisher-supplied handlers always win.

| Entity class | Property | Effect |
|---|---|---|
| circuit | `switch/relay` | Updates the `RelayResolver` user override, which the circuits on a multi-load breaker share (`RelayResolver.share`) where the variant publishes one as a device per protected circuit |
| circuit | `load-shed/priority` | Updates the emitter's priority override, held once for the circuits on such a breaker (refused on a never-backup or commissioned-system circuit) |
| panel | `shed/asserted-islanding-state` | Updates the consumer-asserted islanding override, accepted only while a battery link is not `OK` (under `span-alpha-test-b2`, only while it is `LOST` or `DEGRADED`; see below) |
| evse | `config/user-max-charge-current` | Sets the per-EVSE user charge-current ceiling, which is unpublished until first set (published at `max-current-a` from the start by the span variant under firmware before release 202639; see [Firmware-keyed conventions](#firmware-keyed-conventions)); an integer, clamped into `[6, max-charge-current]` (the advertised `$format`), anything else refused |

### Relay state precedence

```text
locked > /set override > load-shed > default-CLOSED
```

- **Locked** circuits (`relay-behavior` of `always-on` or `non-controllable`, or explicit `always-on: true`) ignore both `/set` and load-shed; the relay is permanently CLOSED and `switch/relay-requester` reports `CONFIGURATION`. One bit governs both paths, because `relay-controllable` is defined as the relay being openable "by command or automatic shed", and the enclosure model says the host never opens a circuit commissioned locked. The same bit suppresses `$settable` on `switch/relay` and sets `switch/relay-controllable`, so the description and the values cannot disagree.
- **Never-backup** circuits (`never-backup: true`) are the *other* commissioning lock, and it is on a different property: the circuit is commissioned permanently `OFF_GRID`, so its `load-shed/priority` carries no `$settable` and a `/set` on it is refused. The relay itself is not locked — a never-backup circuit is shed like any other `OFF_GRID` circuit when the panel islands, and that open is attributed to `LOAD_SHED` like any other shed. The lock is not a second requester value: `switch/relay-requester` answers who drove the relay, and the auto-shed logic did. At rest, closed, the circuit reports `NONE`. The two locks are independent: either, both or neither may be commissioned on a circuit. Note that the priority *value* `NEVER` is not a lock at all — it means "never shed" and stays settable.
- A `/set` override takes effect on the next tick, with no debounce, and can override a safety-shed. `switch/relay-requester` reports `USER`.
- Load-shed applies only when there is no `/set` override. `switch/relay-requester` reports `LOAD_SHED`, for every circuit the auto-shed logic opens.
- Default-CLOSED is the resting state when no decision-maker has spoken. `switch/relay-requester` reports `NONE`.

Relay changes reach the wire on the next `publish_tick`, bounded by the publisher's tick cadence (typically 1.0 s).

### Islanding assertion

The internal handler for `shed/asserted-islanding-state` does what a SPAN panel does. It accepts `ON_GRID` or `OFF_GRID` only while the panel's link to some battery is not known to be healthy: before the first tick, when a battery is configured but no link has been observed, and afterwards while some battery's link, as of the last tick, is not `OK`. It ignores every other write, `NONE` included, since only the panel clears an assertion; an ignored write leaves the published value unchanged, which is how a consumer sees the refusal. Once every battery link has been `OK` for `ASSERTION_CLEAR_AFTER_S` (30 s) of tick time, the emitter clears an active assertion to `NONE`, and any unhealthy tick restarts that wait. The assertion is published and nothing else: load shedding and the MID still follow `grid_online`.

## Energy integration

`EnergyIntegrator` accumulates per-circuit (and per-EVSE) `consumed_wh` / `produced_wh` across ticks using `dt = current_time - last_tick_time` per instance. Circuits that share a multi-load breaker's meter, where the variant publishes them as one device each, share one register, which integrates the sum of their loads once and which every one of them publishes; seeding any of them seeds it. Seed values at startup with `emitter.seed_energy("kitchen", consumed_wh=12345.0, produced_wh=0.0)`, or via the manifest `initial-consumed-wh` / `initial-produced-wh` keys. Either path adds a new circuit to a running deployment without zeroing existing accumulators.

## Tab-to-leg convention

`legs_for_tabs((tab, ...)) -> tuple[Leg, ...]` in `ebus_panel_sim.conventions.tab_legs` is the single source of truth for the US residential split-phase convention. Spaces are numbered odd down the left column and even down the right, and the legs alternate by row, so spaces 1 and 2 land on L1, 3 and 4 on L2, and so on. A tab's leg follows from its number alone, so on a panel whose spaces start at 9, 9 and 10 are on L1. A 240 V circuit takes two spaces one above the other in a column, such as 1 and 3, which span both legs, and a definition whose two-pole circuit has any other footprint is rejected: one space; two of one row, which share a leg; two of one column that are not adjacent, such as 1 and 5, which share a leg, or 1 and 7; two in different columns, such as 2 and 3 or 1 and 4; or three or more. Every two-pole circuit in the reference captures sits on spaces n and n + 2 ([#84](https://github.com/electrification-bus/distribution-enclosure-simulator/issues/84)). A panel numbered sequentially down one column, which the specification also allows, is not modelled; a definition numbered that way has its two-pole circuits on consecutive spaces and is rejected. The lugs' per-leg currents go through it: each circuit's current lies on its legs with its sign, a leg's currents add, and each leg publishes the magnitude of its sum, the RMS current `current-{a,b}` names, so a circuit feeding back offsets the loads on its leg. A circuit's meter current does not: a circuit alone reads its power over line-to-neutral voltage, or line-to-line if two-pole, and circuits sharing a breaker's meter read it per breaker space, a single-pole circuit's current lying on its own space and a two-pole circuit's on both (`panel_meter.shared_meter_current_a`). It is isolated so non-US / 3-phase support can land there later without touching `PanelMeter` or the per-leg current calculations.

## Snapshot read-back

`emitter.last_snapshot` returns the most recently published `EbusPanelSnapshot`. Consumers (dashboards, HA-API endpoints) read aggregated state through this property; they do not construct snapshots.

## What lives where

| Concern | Owner |
|---|---|
| Homie wire mechanics (`$description`/`$state`, parent-child arrays, retained topics + value encoding, LWT) | ebus-sdk (emitter builds the `Device` tree + capability nodes and drives the start/stop lifecycle) |
| Device profiles, mapping descriptors and spec catalogs | emitter |
| Property graph and diff publishing | ebus-devicekit |
| Settable-property routing (`/set` to internal state) | ebus-devicekit's registry, emitter's handlers |
| Relay state machine (locked > /set > shed > default-CLOSED) | emitter |
| BESS dispatch + SOC/SOE integration | emitter |
| Load-shedding policy (SOC threshold, off-grid priority) | emitter |
| Islanding-assertion acceptance and clearing | emitter |
| Energy integration + per-leg current + panel meter aggregation | emitter |
| Device identity + static attributes (vendor, serial, ratings, tabs) | publisher (via manifest) |
| Per-circuit / per-EVSE signed power, `current_time`, `grid_online`, envelope, battery link health, a hybrid battery's PV, the production of PV inverters no circuit feeds | publisher (per tick) |
| Weather, schedules, rates, modelling, recorder/replay history | publisher |
