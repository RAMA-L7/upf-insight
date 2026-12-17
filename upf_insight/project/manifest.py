"""Project manifests - validate a design, not a pile of files.

A real design is rarely one UPF file. A top-level file composes block-level
files through ``load_upf``, and a corpus often also carries alternative or
partitioned files that describe *different* configurations of the same
design. Passing every file on one command line either misses the children
(UPF-100 "loaded UPF file missing") or validates alternatives together
(duplicate top-level supplies, invented conflicts).

A manifest names exactly the files that compose one design::

    {"name": "soc", "design_top": "soc_top",
     "files": ["top.upf", "blocks/cpu.upf"], "resolve_loads": true}

Semantics
---------
- Paths are relative to the manifest file. Absolute entries are rejected so a
  manifest stays portable.
- ``files`` is load order: declared order is preserved and duplicates are
  dropped keeping the first occurrence.
- ``resolve_loads`` (default false) appends the ``load_upf`` children found in
  the declared files, recursively. A child resolves relative to the file that
  loads it, is bounded in depth and count, never loops on a cycle, and is
  de-duplicated. A missing child is *reported*, never invented: UPF-100 stays
  the rule that owns that verdict.
- Every composed file also carries the scope it is loaded into
  (``Manifest.file_scopes``, parallel to ``files``). The loader walks each
  file's command stream through ``set_scope`` - including the injected
  ``set_scope`` records the preprocessor emits for ``[set_scope X]`` - so a
  child loaded inside ``set_scope btb`` is validated at ``btb``, not at the
  parent's final cursor. A file loaded more than once keeps its first load
  scope (the input set stays de-duplicated).
- ``design_top`` is an optional project-level override of the design top
  declared inside the files.

The loader never raises on malformed input: it returns a :class:`Manifest`
whose ``errors`` list says exactly what is wrong.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Tuple

from ..preprocess.upf_preprocess import (
    normalize_scope,
    preprocess_file,
    scope_transition,
    tcl_raw_words,
)

#: ``load_upf`` expansion is bounded so a pathological corpus cannot hang a
#: run: nested loads deeper than this are reported, not followed.
MAX_LOAD_DEPTH = 16

#: Upper bound on the composed file set (declared files included).
MAX_LOAD_FILES = 512

#: Keys a manifest may declare. Unknown keys are errors, not silently ignored:
#: a typo like ``"file"`` would otherwise compose nothing and look valid.
_MANIFEST_KEYS = ("name", "design_top", "files", "resolve_loads")

# load_upf resolution statuses (deterministic report vocabulary)
LOAD_RESOLVED = "resolved"          # newly added to the composed input set
LOAD_ALREADY = "already-loaded"     # already part of the input set
LOAD_MISSING = "missing"            # child file does not exist on disk
LOAD_CYCLE = "cycle"                # child is an ancestor of itself
LOAD_UNRESOLVED = "unresolved"      # argument is not a literal path
LOAD_DEPTH_LIMIT = "depth-limit"    # MAX_LOAD_DEPTH reached
LOAD_COUNT_LIMIT = "count-limit"    # MAX_LOAD_FILES reached

#: Canonical order for reports (never hash order).
LOAD_STATUS_ORDER = (
    LOAD_RESOLVED,
    LOAD_ALREADY,
    LOAD_MISSING,
    LOAD_CYCLE,
    LOAD_UNRESOLVED,
    LOAD_DEPTH_LIMIT,
    LOAD_COUNT_LIMIT,
)


@dataclass(frozen=True)
class LoadEntry:
    """One ``load_upf`` reference encountered while composing a project."""

    parent: str               # file containing the load_upf command
    requested: str            # argument exactly as written in the UPF
    resolved: Optional[str]   # path the argument maps to, when it maps
    status: str               # one of the LOAD_* statuses
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "parent": self.parent,
            "requested": self.requested,
            "resolved": self.resolved,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class Manifest:
    """A loaded project manifest plus its composition report.

    ``files`` is the ordered, de-duplicated input set (declared files in
    declared order, then resolved ``load_upf`` children). ``loads`` records
    every child reference, resolved or not. ``errors`` is non-empty exactly
    when the manifest itself is unusable - a missing ``load_upf`` child is a
    finding for UPF-100, not a manifest error.
    """

    path: str
    name: str = ""
    design_top: str = ""
    resolve_loads: bool = False
    files: List[str] = field(default_factory=list)
    #: Parallel to ``files``: the scope each file is loaded into ("." = top).
    file_scopes: List[str] = field(default_factory=list)
    loads: List[LoadEntry] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def scoped_files(self) -> List[Tuple[str, str]]:
        """``(file, initial scope)`` pairs, in load order."""
        return list(zip(self.files, self.file_scopes))

    def load_counts(self) -> dict:
        """Status -> count, in canonical status order (deterministic)."""
        counts = {}
        for entry in self.loads:
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return {status: counts[status] for status in LOAD_STATUS_ORDER
                if status in counts}

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "name": self.name,
            "design_top": self.design_top,
            "resolve_loads": self.resolve_loads,
            "files": list(self.files),
            "file_scopes": list(self.file_scopes),
            "scoped_files": [list(pair) for pair in self.scoped_files],
            "loads": [entry.to_dict() for entry in self.loads],
            "load_counts": self.load_counts(),
            "errors": list(self.errors),
        }


def _identity(path: str) -> str:
    """Case/normalization-insensitive identity for de-duplication."""
    return os.path.normcase(os.path.abspath(path))


def _tcl_path(token: str) -> Optional[str]:
    """Strip one Tcl quoting layer from a path argument.

    Returns None when the token is not a literal path (Tcl variable or
    command substitution): opening ``$child.upf`` would invent a missing file.
    """
    text = token.strip()
    if len(text) >= 2 and text[0] == "{" and text[-1] == "}":
        text = text[1:-1].strip()
    elif len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    if not text or "$" in text or "[" in text:
        return None
    return text


def _error(manifest: Manifest, message: str) -> None:
    manifest.errors.append(message)


def load_manifest(path: str,
                  max_depth: int = MAX_LOAD_DEPTH,
                  max_files: int = MAX_LOAD_FILES) -> Manifest:
    """Load, validate and (optionally) resolve a project manifest.

    Never raises on malformed input - inspect ``Manifest.errors``. Load
    resolution runs only when the manifest itself is valid and
    ``resolve_loads`` is true.
    """
    manifest_path = os.path.normpath(str(path))
    manifest = Manifest(path=manifest_path)
    base = os.path.dirname(os.path.abspath(manifest_path))

    try:
        # utf-8-sig accepts an optional BOM: manifests are hand-edited and
        # Windows editors commonly add one.
        with open(manifest_path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        _error(manifest, f"cannot read manifest: {exc}")
        return manifest

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        _error(manifest, f"invalid manifest JSON: {exc}")
        return manifest

    if not isinstance(data, dict):
        _error(manifest, "manifest must be a JSON object "
                         '({"files": [...], ...})')
        return manifest

    for key in sorted(set(data) - set(_MANIFEST_KEYS)):
        _error(manifest, f"unknown manifest key '{key}' "
                         f"(allowed: {', '.join(_MANIFEST_KEYS)})")

    name = data.get("name", "")
    if name is not None and not isinstance(name, str):
        _error(manifest, "'name' must be a string")
    else:
        manifest.name = (name or "").strip()

    design_top = data.get("design_top", "")
    if design_top is not None and not isinstance(design_top, str):
        _error(manifest, "'design_top' must be a string")
    else:
        manifest.design_top = (design_top or "").strip()

    resolve_loads = data.get("resolve_loads", False)
    if not isinstance(resolve_loads, bool):
        _error(manifest, "'resolve_loads' must be true or false")
    else:
        manifest.resolve_loads = resolve_loads

    raw_files = data.get("files")
    if raw_files is None:
        _error(manifest, "'files' is required (a non-empty list of UPF "
                         "paths relative to the manifest)")
        raw_files = []
    elif not isinstance(raw_files, list):
        _error(manifest, "'files' must be a list of UPF paths")
        raw_files = []
    elif not raw_files:
        _error(manifest, "'files' must not be empty")

    seen = set()
    for index, entry in enumerate(raw_files):
        if not isinstance(entry, str) or not entry.strip():
            _error(manifest, f"files[{index}]: expected a non-empty path "
                             f"string")
            continue
        entry = entry.strip()
        drive, _ = os.path.splitdrive(entry)
        if os.path.isabs(entry) or drive:
            _error(manifest, f"files[{index}]: '{entry}' is absolute; "
                             f"paths are relative to the manifest")
            continue
        resolved = os.path.normpath(os.path.join(base, entry))
        identity = _identity(resolved)
        if identity in seen:
            continue
        seen.add(identity)
        if not os.path.isfile(resolved):
            _error(manifest, f"files[{index}]: '{entry}' not found "
                             f"(resolved to {resolved})")
            continue
        manifest.files.append(resolved)

    if manifest.resolve_loads and manifest.ok:
        _expand_loads(manifest, max_depth=max_depth, max_files=max_files)
    return manifest


def resolve_loads(files: Iterable[str],
                  max_depth: int = MAX_LOAD_DEPTH,
                  max_files: int = MAX_LOAD_FILES) -> Manifest:
    """Compose an explicit file list plus its transitive ``load_upf`` closure.

    The same bounded, cycle-safe expansion used by a manifest with
    ``resolve_loads: true``, without requiring a JSON manifest on disk (a
    corpus is often just a directory of UPF files). Declared order is
    preserved and duplicates are dropped keeping the first occurrence; a
    child resolves relative to the file that loads it. Missing declared files
    and missing ``load_upf`` children are reported, never invented.
    """
    manifest = Manifest(path="")
    seen = set()
    for entry in files:
        resolved = os.path.normpath(str(entry))
        identity = _identity(resolved)
        if identity in seen:
            continue
        seen.add(identity)
        if not os.path.isfile(resolved):
            _error(manifest, f"cannot read '{resolved}': file not found")
            continue
        manifest.files.append(resolved)
    if manifest.ok:
        _expand_loads(manifest, max_depth=max_depth, max_files=max_files)
    return manifest


def _word_value(token: str) -> str:
    """Strip one Tcl quoting layer from an option value (never rejects)."""
    text = token.strip()
    if len(text) >= 2 and text[0] == "{" and text[-1] == "}":
        return text[1:-1].strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return text


def _scope_of_load(scope: str, words: List[str]) -> str:
    """Scope a ``load_upf`` loads into: ``-scope`` composed onto ``scope``."""
    for i, word in enumerate(words):
        if word == "-scope" and i + 1 < len(words):
            value = _word_value(words[i + 1])
            if value:
                return scope_transition(scope, value)
    return scope


def _expand_loads(manifest: Manifest, max_depth: int,
                  max_files: int) -> None:
    """Append ``load_upf`` children breadth-first, in deterministic order.

    Declared files keep their order; children are appended in the order the
    loading files reference them. Each file is scanned exactly once. The
    ancestor chain of every queued file is kept so a real cycle is reported as
    such instead of being mistaken for a duplicate.

    Each queue entry carries the scope the file is loaded into. While a file
    is scanned, ``set_scope`` records (including the injected ones the
    preprocessor emits for ``[set_scope X]``) move a cursor, and a child is
    queued with the cursor in effect at its ``load_upf``. ``Manifest.file_scopes``
    stays parallel to ``Manifest.files`` so the engine can start every file at
    the scope it was loaded into.
    """
    while len(manifest.file_scopes) < len(manifest.files):
        manifest.file_scopes.append(".")
    included = {_identity(p) for p in manifest.files}
    # (path, initial scope, depth, ancestor identities)
    queue = [(p, s, 0, ()) for p, s in zip(manifest.files,
                                          manifest.file_scopes)]
    index = 0
    while index < len(queue):
        path, scope, depth, ancestors = queue[index]
        index += 1
        chain = ancestors + (_identity(path),)
        try:
            records = preprocess_file(path, initial_scope=scope)
        except (OSError, ValueError) as exc:
            _error(manifest, f"cannot read '{path}': {exc}")
            continue
        current = normalize_scope(scope)
        for record in records:
            try:
                words = tcl_raw_words(record.text)
            except Exception:  # never let a malformed record crash the load
                words = record.text.split()
            if not words:
                continue
            command = words[0].lower()
            if command == "set_scope":
                if record.unresolved:
                    # The builder skips unresolved commands, so the
                    # composition cursor must not move either: a literal
                    # '$UNDEF' is not a scope.
                    continue
                target = _word_value(words[1]) if len(words) > 1 else "."
                current = scope_transition(current, target)
                continue
            if command != "load_upf":
                continue
            requested = words[1] if len(words) > 1 else ""
            target = _tcl_path(requested) if requested else None
            if target is None:
                detail = ("load_upf has no file argument" if not requested
                          else "load_upf argument is a Tcl expression, "
                               "not a literal path")
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=None,
                    status=LOAD_UNRESOLVED, detail=detail))
                continue
            resolved = os.path.normpath(
                os.path.join(os.path.dirname(path), target))
            identity = _identity(resolved)
            if identity in chain:
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=resolved,
                    status=LOAD_CYCLE,
                    detail="load_upf cycle: the child is its own ancestor"))
                continue
            if identity in included:
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=resolved,
                    status=LOAD_ALREADY,
                    detail="already part of the input set"))
                continue
            if not os.path.isfile(resolved):
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=resolved,
                    status=LOAD_MISSING,
                    detail="child file not found; left to UPF-100"))
                continue
            if depth + 1 > max_depth:
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=resolved,
                    status=LOAD_DEPTH_LIMIT,
                    detail=f"MAX_LOAD_DEPTH ({max_depth}) reached"))
                continue
            if len(included) >= max_files:
                manifest.loads.append(LoadEntry(
                    parent=path, requested=requested, resolved=resolved,
                    status=LOAD_COUNT_LIMIT,
                    detail=f"MAX_LOAD_FILES ({max_files}) reached"))
                continue
            included.add(identity)
            child_scope = _scope_of_load(current, words)
            manifest.files.append(resolved)
            manifest.file_scopes.append(child_scope)
            queue.append((resolved, child_scope, depth + 1, chain))
            manifest.loads.append(LoadEntry(
                parent=path, requested=requested, resolved=resolved,
                status=LOAD_RESOLVED))


__all__ = [
    "LOAD_ALREADY",
    "LOAD_COUNT_LIMIT",
    "LOAD_CYCLE",
    "LOAD_DEPTH_LIMIT",
    "LOAD_MISSING",
    "LOAD_RESOLVED",
    "LOAD_STATUS_ORDER",
    "LOAD_UNRESOLVED",
    "MAX_LOAD_DEPTH",
    "MAX_LOAD_FILES",
    "LoadEntry",
    "Manifest",
    "load_manifest",
    "resolve_loads",
]
