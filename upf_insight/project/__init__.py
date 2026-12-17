"""Project composition - validate one design, not a pile of UPF files."""

from .manifest import (
    MAX_LOAD_DEPTH,
    MAX_LOAD_FILES,
    LoadEntry,
    Manifest,
    load_manifest,
)

__all__ = [
    "MAX_LOAD_DEPTH",
    "MAX_LOAD_FILES",
    "LoadEntry",
    "Manifest",
    "load_manifest",
]
