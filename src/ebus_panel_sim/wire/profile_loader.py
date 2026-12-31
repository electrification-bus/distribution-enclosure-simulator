"""The SPAN variants, over ``ebus-devicekit``'s profile hydration.

The hydration itself is the library's: base ``profiles/*.json`` selections merged
with overlay subdirectories in order and typed against the vendored catalogs. What
stays here is which overlays a SPAN variant is, which is this package's knowledge
and not a distribution enclosure's in general.

``variant='span'`` (the default) merges ``profiles/span/``, the SPAN-vendor surface
and its conformance-latitude overrides. ``variant='span-alpha-test-b2'`` merges
``profiles/span-alpha-test-b2/`` on top: site, busbar and frequency properties and
the commissioning facts a circuit or lugs can carry beyond ``connection/count``,
which the base declares. ``variant='reference'`` loads the spec-conformant base
alone. A variant's release overlays (:func:`ebus_panel_sim.firmware.release_overlays`)
merge last, chosen by the panel's SPAN release build.

The data stays here too. ``catalogs/`` is vendored from the specification at the
commit ``.ebus-spec.json`` pins, and ``profiles/`` describes SPAN hardware; both
repos pinning one copy of the catalogs would make every spec reconciliation in
either a release of the library.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from ebus_devicekit import ProfileTable
from ebus_devicekit import load_profiles as _hydrate

from ebus_panel_sim.firmware import release_overlays

_DEFAULT_DIR = Path(__file__).parent / "profiles"
_CATALOG_DIR = Path(__file__).parent / "catalogs"

Variant = Literal["span", "span-alpha-test-b2", "reference"]

# The overlay subdirectories each variant merges onto the base, in order.
_OVERLAYS: dict[str, tuple[str, ...]] = {
    "span": ("span",),
    "span-alpha-test-b2": ("span", "span-alpha-test-b2"),
    "reference": (),
}


def load_profiles(
    directory: Path = _DEFAULT_DIR,
    *,
    variant: Variant = "span",
    catalog_dir: Path = _CATALOG_DIR,
    release: int | None = None,
) -> ProfileTable:
    """Hydrate this package's profiles for ``variant``, adding the overlays its
    panel's SPAN release build brings."""
    return _hydrate(
        directory,
        catalog_dir=catalog_dir,
        overlays=(*_OVERLAYS[variant], *release_overlays(variant, release)),
    )
