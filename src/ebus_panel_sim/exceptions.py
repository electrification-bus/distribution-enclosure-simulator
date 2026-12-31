"""Public exception hierarchy for ebus-panel-sim.

Three of these are raised by the shared wire layer rather than here, so they are
``ebus-devicekit``'s classes re-exported, not copies: a caller catching
``ManifestValidationError`` must catch the one the library actually raises. They
subclass its ``WireError``, which ``EmitterError`` aliases, so ``except
EmitterError`` still catches every error this package can raise and
``test_all_exceptions_subclass_emitter_error`` still means what it meant.

The alias runs the other way round from the names: ``WireError`` is the real
class and ``EmitterError`` the alias for it, because the library cannot depend on
this package.
"""

from __future__ import annotations

from ebus_devicekit import (
    ManifestValidationError,
    MissingSetterError,
    ProfileValidationError,
    WireError,
)

EmitterError = WireError
"""Base class for all emitter errors. ``ebus-devicekit``'s ``WireError``, so that
an error raised in the wire layer and one raised here are caught alike."""


class RuntimeSpecValidationError(EmitterError):
    """A RuntimeSpec is structurally invalid or references manifest entities that do not
    exist."""


class EmitterStateError(EmitterError):
    """Emitter operation called in the wrong state (e.g. tick() before start(), start()
    against a disconnected MQTT client)."""


class UnknownReferenceCaptureError(EmitterError, LookupError):
    """``load_reference_capture`` was given a name the package ships no reference
    capture under. ``name`` is that name and ``known`` the names it ships."""

    def __init__(self, name: str, known: tuple[str, ...]) -> None:
        self.name = name
        self.known = known
        super().__init__(f"No reference capture {name!r}; the package ships {', '.join(known)}")


__all__ = [
    "EmitterError",
    "EmitterStateError",
    "ManifestValidationError",
    "MissingSetterError",
    "ProfileValidationError",
    "RuntimeSpecValidationError",
    "UnknownReferenceCaptureError",
    "WireError",
]
