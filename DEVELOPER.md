# Developer Guide

## Prerequisites

- Python >= 3.11 (`pyproject.toml` sets `requires-python = ">=3.11"`); developed and CI-tested on 3.11 and 3.14
- [uv](https://docs.astral.sh/uv/) (`brew install uv` on macOS)

## Setup

```bash
# Clone and enter the repo
git clone https://github.com/electrification-bus/distribution-enclosure-simulator.git
cd distribution-enclosure-simulator

# Create venv and install all dependencies (runtime + dev)
# uv reads pyproject.toml and uv.lock, creates .venv/ automatically
uv sync --group dev

# Install pre-commit hooks
uv run pre-commit install
```

That's it. The `.venv/` directory is created in the project root and `uv.lock` pins exact versions for reproducible installs.

## Common Commands

```bash
# Run the standalone example (a publisher driving the emitter over a broker)
uv run python examples/run_forty_tab_minimal.py

# Run tests
uv run pytest

# Lint + format
uv run ruff check --fix src tests
uv run ruff format src tests

# Type check (strict; matches the pre-commit hook)
uv run mypy --strict src/ebus_panel_sim tests

# Add a new dependency
uv add <package>          # runtime
uv add --group dev <pkg>  # dev only

# Take a newer version of a dependency. The pins here are floors with no
# ceilings, so a plain `uv lock` keeps the version already locked: it still
# satisfies the floor, and uv does not upgrade what it does not have to. Clearing
# the cache does not change that. Name the package to move instead.
uv lock --upgrade-package <package>

# Only if that still reports the old version for a release published minutes ago:
# uv's copy of the index can be stale, and neither --refresh nor --refresh-package
# replaces it. --force is needed wherever uv-launched MCP servers hold an
# exclusive lock on ~/.cache/uv, which is most development machines here;
# without it the clean waits and then times out.
uv cache clean <package> --force
```

To check that a change is wire-neutral, compare the retained tree before and after it, but drop `$description.version` first: it is a wall-clock stamp, so two runs never match byte for byte otherwise. `tests/test_definition.py`'s `_stable` does this.

This package is a publisher library. Its one console entry point, `panel-sim-capture` (`[project.scripts]` in `pyproject.toml`), writes a panel definition from a published panel tree. The `examples/` directory is the runnable demonstration of correct output.

## Pre-commit Hooks

Every commit is validated by:

| Hook | What it checks |
|---|---|
| **ruff** | Lint rules (E, F, W, I, UP, B, SIM, TCH, RUF) with auto-fix |
| **ruff-format** | Consistent formatting |
| **mypy --strict** | Full strict type checking across `src/ebus_panel_sim` and `tests` |
| **trailing-whitespace** | No trailing whitespace |
| **end-of-file-fixer** | Files end with a newline |
| **check-yaml** | Valid YAML syntax |
| **check-added-large-files** | Prevents accidental large file commits |

## Emitter Internals

The emitter is the **wire-facing** half of this package: the publisher driving it (a simulator, a real gateway, or a modelling agent) computes the generation-side physics (solar curves, HVAC modulation, weather, battery schedules) and hands the emitter a per-tick driving signal via `TickInputs`. The emitter derives wire-facing telemetry from that signal and publishes it. It does **not** run the generation models itself.

### Per-tick flow

Each tick, given `TickInputs` (signed power per circuit, current time, grid-online flag, battery link health, the PV a hybrid battery's inverter takes, the production of PV inverters no circuit feeds):

1. Resolve per-circuit relay state, applying strict precedence across command sources (`relay_resolver.py`).
2. Run native-device behaviours that own their own state (`native_devices/`): BESS dispatch (`bess.py`) and load shedding (`load_shedding.py`).
3. Derive gated per-circuit power, then aggregate panel-level meter values (`panel_meter.py`, a pure function).
4. Integrate energy in watt-hours per instance (`energy_integrator.py`).
5. Translate the resulting snapshot into a `PropertyBag` and diff-publish (`wire/bag_builder.py`, then `ebus_devicekit`'s `property_bag` and `publisher`).

Device identity and static attributes come from the publisher once at startup via the `DeviceManifest` (`ebus_devicekit.manifest`); dynamic telemetry is derived here. The split is **identity = manifest, telemetry = derived from TickInputs**.

### Energy Accumulation

Energy integrates over time in watt-hours:

```
delta_energy = power_watts * delta_seconds / 3600
```

Consumed and produced energy are tracked separately per meter, seeded from publisher-supplied starting values: each circuit's own, or one register for the circuits that share a multi-load breaker's meter where the variant publishes one.

### Diffing

Only changed property values are republished each tick (`ebus_devicekit`'s `property_bag` holds the diff cache and its `publisher` owns the loop). Unchanged values are not retransmitted.

## Directory Layout

```
distribution-enclosure-simulator/
  pyproject.toml               # Package metadata, deps, ruff/mypy/pytest config
  uv.lock                      # Pinned dependency versions
  README.md                    # Overview and usage
  DEVELOPER.md                 # This guide
  CHANGELOG.md
  LICENSE
  AGENTS.md                    # Agent rules (no AI attribution in commits)
  .pre-commit-config.yaml
  .python-version
  .github/workflows/
    ci.yaml                    # CI: ruff, ruff-format, mypy --strict, pytest
  examples/
    forty_tab_minimal.yaml     # Example panel definition file
    forty_tab_minimal.ticks.yaml  # Ticks that drive it
    run_forty_tab_minimal.py   # Minimal standalone publisher + emitter demo
  src/ebus_panel_sim/
    __init__.py                # Public surface
    emitter.py                 # Public Emitter facade (wire publisher + native runtime)
    tick_inputs.py             # TickInputs: the publisher/emitter per-tick contract
    manifest_physics.py        # Typed accessor over device metadata (physics fields)
    shared_hardware.py         # Circuits on one multi-load breaker: grouping and validation
    relay_resolver.py          # Per-circuit relay state with strict command precedence
    energy_integrator.py       # Per-instance watt-hour energy accumulator
    panel_meter.py             # Panel-level aggregator (pure function)
    snapshot.py                # Per-tick snapshot dataclasses (internal model)
    exceptions.py              # Public exception hierarchy
    reference_captures/        # Masked real-panel captures (tree, and a recorded definition and ticks where there are any) and their accessor
    conventions/
      tab_legs.py              # Tab-to-leg convention for split-phase panels
    native_devices/            # Emitter-native device behaviours
      bess.py                  # Native BESS (configured, self-driving)
      load_shedding.py         # Native load-shedding controller
      protocol.py              # Native-device tick contract
    wire/                      # This panel's half of the wire layer; the rest is ebus-devicekit
      bag_builder.py           # Snapshot -> PropertyBag translator, and the panel's resolver table
      graph_inputs.py          # The panel's contributions to build_graph: locks, formats, omitted capabilities
      profile_loader.py        # The SPAN variants, over devicekit's profile hydration
      mapping_loader.py        # This package's mapping descriptors, over devicekit's loader
      _sdk_seam.py             # Internal seam over the ebus_sdk client lifecycle (owned-client narrowing, will descriptor)
      profiles/                # Vendored Homie 5 device profiles (JSON), per device type
      mapping/                 # Vendored mapping descriptors (YAML), per device type
      catalogs/                # Vendored spec capability catalogs (JSON); the wire type contract
  tests/                       # pytest suite; paho is patched, so no broker and no socket
    conftest.py
    conventions/               # convention tests
    wire/                      # wire-layer tests
    test_*.py                  # unit tests (manifest, energy, relay, panel meter, ...)
```
