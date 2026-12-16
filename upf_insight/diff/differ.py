"""Semantic UPF diff.

Compares two power-intent models (old vs new) and reports structural changes:
domains added/removed, supply set changes, strategy changes, PST changes.
Mirrors the sdc-tools constraint_diff approach: model-level comparison rather
than raw line diff.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from ..engine.engine import validate


@dataclass
class Change:
    kind: str  # ADD | REMOVE | MODIFY
    what: str  # domain | supply | switch | pst | strategy
    name: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.kind} {self.what} '{self.name}' {self.detail}".strip()


def diff_files(old_path: str, new_path: str) -> List[Change]:
    old = validate([old_path])
    new = validate([new_path])
    return diff_models(old.check.model, new.check.model)


#: Model fields that are provenance, not semantics. Comparing them would mark
#: every object MODIFY whenever unrelated edits shift source line numbers.
_PROVENANCE_FIELDS = frozenset({"declared_line", "declared_file"})


def _semantic_eq(a, b) -> bool:
    """Deep equality ignoring provenance fields (declared_line/file) at any
    depth. Model objects, dicts, lists, and scalars are all handled so that
    purely textual edits never surface as semantic MODIFY changes."""
    if a is b:
        return True
    if hasattr(a, "__dict__") and hasattr(b, "__dict__"):
        return _semantic_eq(vars(a), vars(b))
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a) != set(b):
            return False
        return all(
            k in _PROVENANCE_FIELDS or _semantic_eq(a[k], b[k])
            for k in a
        )
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _semantic_eq(x, y) for x, y in zip(a, b)
        )
    return a == b


def _changed_fields(a, b) -> List[str]:
    """Return sorted field names (excluding provenance) that differ between a and b."""
    da = vars(a) if hasattr(a, "__dict__") else a
    db = vars(b) if hasattr(b, "__dict__") else b
    diffs: List[str] = []
    for k in sorted(set(da) | set(db)):
        if k in _PROVENANCE_FIELDS:
            continue
        if not _semantic_eq(da.get(k), db.get(k)):
            diffs.append(k)
    return diffs


def _diff_strategies(old_list, new_list, kind_name: str) -> List[Change]:
    """Content-aware strategy diff grouped by (scope, domain)."""
    changes: List[Change] = []

    def _group(items):
        grouped = {}
        for item in items:
            key = (getattr(item, "scope", "."), getattr(item, "domain", "") or "?")
            grouped.setdefault(key, []).append(item)
        return grouped

    old_groups = _group(old_list)
    new_groups = _group(new_list)

    for key in sorted(set(old_groups) | set(new_groups)):
        scope, domain = key
        label = domain if scope in (".", "") else f"{scope}/{domain}"
        subj = f"{kind_name}:{label}"
        o_items = old_groups.get(key, [])
        n_items = new_groups.get(key, [])
        paired = min(len(o_items), len(n_items))
        for idx in range(paired):
            if not _semantic_eq(o_items[idx], n_items[idx]):
                fields = _changed_fields(o_items[idx], n_items[idx])
                detail = f"changed {', '.join(fields)}" if fields else "modified"
                changes.append(Change("MODIFY", "strategy", subj, detail))
        for _ in range(paired, len(n_items)):
            changes.append(Change("ADD", "strategy", subj, f"added {kind_name}"))
        for _ in range(paired, len(o_items)):
            changes.append(Change("REMOVE", "strategy", subj, f"removed {kind_name}"))
    return changes


def diff_models(old, new) -> List[Change]:
    changes: List[Change] = []

    def _dict_diff(old_map, new_map, what):
        for name in sorted(set(new_map) - set(old_map)):
            changes.append(Change("ADD", what, name))
        for name in sorted(set(old_map) - set(new_map)):
            changes.append(Change("REMOVE", what, name))
        for name in sorted(set(old_map) & set(new_map)):
            o, n = old_map[name], new_map[name]
            if not _semantic_eq(o, n):
                changes.append(Change("MODIFY", what, name))

    _dict_diff(old.domains, new.domains, "domain")
    _dict_diff(old.supply_nets, new.supply_nets, "supply_net")
    _dict_diff(old.supply_sets, new.supply_sets, "supply_set")
    _dict_diff(old.switches, new.switches, "switch")
    _dict_diff(old.psts, new.psts, "pst")

    changes.extend(_diff_strategies(old.isolation, new.isolation, "isolation"))
    changes.extend(_diff_strategies(old.level_shifters, new.level_shifters, "level_shifter"))
    changes.extend(_diff_strategies(old.retentions, new.retentions, "retention"))
    changes.extend(_diff_strategies(getattr(old, "repeaters", []), getattr(new, "repeaters", []), "repeater"))
    return changes


__all__ = ["Change", "diff_files", "diff_models"]