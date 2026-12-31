"""The FSR is commissioned state, and ``import-limit`` is derived from it.

The spec calls ``pcs/feed-import-limit`` the Firm Service Rating: the commissioned
firm feed capacity, "the always-on floor", which "cannot be lost" and which it
allows to sit below the main breaker's rating when the service conductor is
smaller. So it is a commissioning fact rather than a function of the breaker, and
measured across the reference captures no ratio against ``main-breaker-rating-a``
or the lugs' service rating reproduces it.

``pcs/import-limit`` is the spec's effective limit, the ``min()`` across the
constraints active this tick, and ``pcs/binding-constraint`` names the class that
set it. Every reference capture commissions the FSR alone, so in all of them the
minimum is taken over one element and the choice is invisible: the two tests that
enable a second constraint are what pin it, in both directions."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from ebus_panel_sim import (
    DeviceManifest,
    Emitter,
    ManifestValidationError,
    PanelDefinition,
    SetterRegistry,
    load_definition,
    load_ticks,
)

from .conftest import PahoRecorder

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
_PANEL = "ebus/5/example-40t-001/pcs"


def _example(**md: str) -> PanelDefinition:
    example = load_definition(_EXAMPLES / "forty_tab_minimal.yaml")
    return dataclasses.replace(
        example,
        manifest=DeviceManifest(
            instances=tuple(
                dataclasses.replace(i, metadata={**i.metadata, **md})
                if i.entity_class == "panel"
                else i
                for i in example.manifest.instances
            )
        ),
    )


def _published(
    rec: PahoRecorder, definition: PanelDefinition, *, grid: bool = True
) -> dict[str, str]:
    emitter = Emitter.from_definition(definition, SetterRegistry())
    emitter.start()
    tick = load_ticks(_EXAMPLES / "forty_tab_minimal.ticks.yaml")[0]
    emitter.publish_tick(dataclasses.replace(tick, grid_online=grid))
    return rec.retained


def test_a_commissioned_fsr_is_published_and_sets_the_import_limit(rec: PahoRecorder) -> None:
    retained = _published(
        rec,
        _example(**{"feed-import-limit-enablement": "ENABLED", "feed-import-limit-a": "160.0"}),
    )
    assert retained[f"{_PANEL}/feed-import-limit"] == "160.0"
    assert retained[f"{_PANEL}/feed-import-limit-enablement"] == "ENABLED"
    assert retained[f"{_PANEL}/feed-import-limit-active"] == "true"
    assert retained[f"{_PANEL}/import-limit"] == "160.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "FSR"


def test_the_fsr_enforces_on_grid_too(rec: PahoRecorder) -> None:
    """Unlike the off-grid limit, which binds only while islanded, the FSR is the
    always-on floor: nothing about the grid gates it."""
    on = _published(
        rec,
        _example(**{"feed-import-limit-enablement": "ENABLED", "feed-import-limit-a": "160.0"}),
        grid=True,
    )
    assert on[f"{_PANEL}/feed-import-limit-active"] == "true"
    assert on[f"{_PANEL}/binding-constraint"] == "FSR"


def test_a_panel_commissioning_no_limit_at_all_publishes_what_it_published_before(
    rec: PahoRecorder,
) -> None:
    """A definition that commissions no limit of any kind keeps the pre-existing
    wire exactly. This is narrower than it looks: a definition that commissions an
    off-grid limit does see import-limit and binding-constraint move while
    islanded, which the next two tests pin, because before this change
    import-limit was a flat default that no limit ever reached."""
    retained = _published(rec, _example())
    assert retained[f"{_PANEL}/feed-import-limit"] == "0.0"
    assert retained[f"{_PANEL}/feed-import-limit-enablement"] == "UNCONFIGURED"
    assert retained[f"{_PANEL}/feed-import-limit-active"] == "false"
    assert retained[f"{_PANEL}/import-limit"] == "0.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "NONE"


@pytest.mark.parametrize("enablement", ["UNCONFIGURED", "DISABLED"])
def test_an_fsr_not_enabled_does_not_bind(rec: PahoRecorder, enablement: str) -> None:
    retained = _published(
        rec,
        _example(**{"feed-import-limit-enablement": enablement, "feed-import-limit-a": "160.0"}),
    )
    assert retained[f"{_PANEL}/feed-import-limit"] == "0.0"
    assert retained[f"{_PANEL}/feed-import-limit-active"] == "false"
    assert retained[f"{_PANEL}/binding-constraint"] == "NONE"


def test_an_enabled_fsr_without_a_value_is_refused() -> None:
    with pytest.raises(ManifestValidationError, match="required while the limit is ENABLED"):
        Emitter.from_definition(
            _example(**{"feed-import-limit-enablement": "ENABLED"}), SetterRegistry()
        )


def test_the_lower_of_two_active_limits_binds_when_the_fsr_is_higher(rec: PahoRecorder) -> None:
    """Islanded with both commissioned, the off-grid limit is the lower, so it is
    the minimum and it is what binding-constraint names. Taking the maximum here
    would publish 160.0 / FSR."""
    retained = _published(
        rec,
        _example(
            **{
                "feed-import-limit-enablement": "ENABLED",
                "feed-import-limit-a": "160.0",
                "off-grid-import-limit-enablement": "ENABLED",
                "off-grid-import-limit-a": "50.0",
            }
        ),
        grid=False,
    )
    assert retained[f"{_PANEL}/import-limit"] == "50.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "OFF_GRID"


def test_the_lower_of_two_active_limits_binds_when_the_fsr_is_lower(rec: PahoRecorder) -> None:
    """The same comparison the other way round, so neither test passes under a
    rule that simply always prefers one constraint class."""
    retained = _published(
        rec,
        _example(
            **{
                "feed-import-limit-enablement": "ENABLED",
                "feed-import-limit-a": "40.0",
                "off-grid-import-limit-enablement": "ENABLED",
                "off-grid-import-limit-a": "50.0",
            }
        ),
        grid=False,
    )
    assert retained[f"{_PANEL}/import-limit"] == "40.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "FSR"


def test_the_off_grid_limit_does_not_bind_while_on_grid(rec: PahoRecorder) -> None:
    """It is active only while islanded, so on grid the FSR is the sole constraint
    even though the off-grid limit is both ENABLED and lower."""
    retained = _published(
        rec,
        _example(
            **{
                "feed-import-limit-enablement": "ENABLED",
                "feed-import-limit-a": "160.0",
                "off-grid-import-limit-enablement": "ENABLED",
                "off-grid-import-limit-a": "50.0",
            }
        ),
        grid=True,
    )
    assert retained[f"{_PANEL}/import-limit"] == "160.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "FSR"


@pytest.mark.parametrize(("key", "path"), [("pcs-enabled", "enabled"), ("pcs-active", "active")])
@pytest.mark.parametrize("value", ["true", "false"])
def test_the_pcs_flags_are_commissioned(
    rec: PahoRecorder, key: str, path: str, value: str
) -> None:
    """Both carry each value under both variants across the captures, so neither
    follows from the variant or from any limit this package models."""
    retained = _published(rec, _example(**{key: value}))
    assert retained[f"{_PANEL}/{path}"] == value


def test_an_off_grid_limit_alone_is_inert_on_grid(rec: PahoRecorder) -> None:
    """The half of the old behaviour that does carry over: on grid the off-grid
    limit is not active, so a panel commissioning only that one still publishes the
    0.0 and NONE it published before."""
    retained = _published(
        rec,
        _example(
            **{
                "off-grid-import-limit-enablement": "ENABLED",
                "off-grid-import-limit-a": "47.9",
            }
        ),
        grid=True,
    )
    assert retained[f"{_PANEL}/import-limit"] == "0.0"
    assert retained[f"{_PANEL}/binding-constraint"] == "NONE"


def test_an_off_grid_limit_alone_binds_once_islanded(rec: PahoRecorder) -> None:
    """And the half that does not. A definition commissioning no FSR but an ENABLED
    off-grid limit published import-limit 0.0 and binding-constraint NONE while
    islanded, because import-limit was a flat default; it now publishes the limit
    that is actually enforced. The values are what pcs.md defines, so the change is
    a fix, but it is a wire change for a publisher that commissions this limit and
    not the FSR."""
    retained = _published(
        rec,
        _example(
            **{
                "off-grid-import-limit-enablement": "ENABLED",
                "off-grid-import-limit-a": "47.9",
            }
        ),
        grid=False,
    )
    assert retained[f"{_PANEL}/import-limit"] == "47.9"
    assert retained[f"{_PANEL}/binding-constraint"] == "OFF_GRID"
