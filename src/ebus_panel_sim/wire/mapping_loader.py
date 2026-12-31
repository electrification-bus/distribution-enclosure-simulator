"""This package's mapping descriptors, over ``ebus-devicekit``'s loader.

The loader and the descriptor types are the library's; what stays here is where
this package keeps its ``mapping/*.yaml``, which describe how a distribution
enclosure's devices are placed in the Homie tree.
"""

from __future__ import annotations

from pathlib import Path

from ebus_devicekit import MappingTable
from ebus_devicekit import load_mapping_table as _load

_DEFAULT_DIR = Path(__file__).parent / "mapping"


def load_mapping_table(directory: Path = _DEFAULT_DIR) -> MappingTable:
    """Load this package's mapping descriptors."""
    return _load(directory)
