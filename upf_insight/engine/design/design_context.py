"""Design context - the netlist/design snapshot UPF-080…084 validate against.

v1 is UPF-only, so design-aware rules (layer 6) are silent unless a design
context is supplied. The context is a minimal, deterministic JSON description
of the design:

.. code-block:: json

    {
      "instances": {
        "u_cpu": {"module": "cpu_core", "sequential": true},
        "u_io":  {"module": "io_block",  "sequential": false}
      },
      "ports": ["clk", "reset_n", "iso_en"],
      "signals": {
        "req_a": {"driver": "u_cpu", "receivers": ["u_io"]}
      },
      "pg_pins": {
        "cpu_core": ["VDD", "VSS"],
        "io_block": ["VDD_IO", "VSS"]
      }
    }

The flat view above is the original contract and stays authoritative for the
design-aware rules. On top of it a context may carry scope-qualified views
(populated by the structural netlist parser) so repeated block instances do
not collide:

- ``scoped_instances``: hierarchical instance path -> :class:`Instance`
  (e.g. ``"soc_top/u_cpu/u_alu"``);
- ``children``: parent scope path -> child instance names (the child path is
  ``parent + "/" + name``);
- ``ports_by_module``: module name -> that module's (bus-expanded) ports;
- ``scoped_signals``: owning scope path -> ``{signal: {driver, receivers}}``.

All four are optional and empty for old flat snapshots: :meth:`from_dict`
still loads the original JSON unchanged, and :meth:`to_dict` only adds the
new keys when they hold data.

The structural netlist parser in :mod:`netlist_parser` emits this shape (or
tools can emit it directly). Rules consult :class:`DesignContext` and stay
silent when it is absent, keeping the honest support boundary
(NETLIST_REQUIRED).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

_ELEMENT_INDEX_RE = re.compile(r"\[[^\]]*\]")


def _normalize_element(name: str) -> str:
    """Normalize a UPF-style element path for structural matching.

    UPF writes generate-array elements as ``INST_LOOP[0].ram_instance`` while
    the parser records ``.../INST_LOOP/ram_instance`` (generate loops are not
    unrolled), so dots become path separators and bit/array indices are
    dropped. Verilog identifiers cannot contain ``.``, so this is safe.
    """
    name = (name or "").strip().strip("/")
    segments: List[str] = []
    for segment in name.replace(".", "/").split("/"):
        segment = _ELEMENT_INDEX_RE.sub("", segment).strip()
        if segment:
            segments.append(segment)
    return "/".join(segments)


def _signal_candidates(name: str) -> List[str]:
    """Progressively shorter names a UPF signal may resolve through.

    ``pkt_i.immed`` -> ``pkt_i``; ``data_i[7]`` -> ``data_i``;
    ``soc/u_cpu/state`` -> ``state``. Ordered most specific first.
    """
    name = (name or "").strip().strip("/")
    if not name:
        return []
    out: List[str] = [name]
    base = name.split("[", 1)[0]
    if base != name:
        out.append(base)
    dotted = base
    while "." in dotted:
        dotted = dotted.rsplit(".", 1)[0]
        if dotted not in out:
            out.append(dotted)
    if "/" in name:
        leaf = name.rsplit("/", 1)[-1]
        for candidate in (leaf, leaf.split("[", 1)[0]):
            if candidate and candidate not in out:
                out.append(candidate)
    return out


@dataclass
class Instance:
    name: str
    module: str = ""
    sequential: bool = False


def _instance_from_spec(name: str, spec: Optional[dict]) -> Instance:
    spec = spec or {}
    return Instance(
        name=spec.get("name") or name,
        module=spec.get("module", ""),
        sequential=bool(spec.get("sequential", False)),
    )


@dataclass
class DesignContext:
    """Netlist snapshot used by the design-aware rule layer."""

    instances: Dict[str, Instance] = field(default_factory=dict)
    ports: List[str] = field(default_factory=list)
    signals: Dict[str, dict] = field(default_factory=dict)  # name -> {driver, receivers}
    pg_pins: Dict[str, List[str]] = field(default_factory=dict)  # module -> pins
    # Scope-qualified views (optional; empty for old flat snapshots).
    scoped_instances: Dict[str, Instance] = field(default_factory=dict)
    children: Dict[str, List[str]] = field(default_factory=dict)
    ports_by_module: Dict[str, List[str]] = field(default_factory=dict)
    scoped_signals: Dict[str, Dict[str, dict]] = field(default_factory=dict)

    # -- flat API (unchanged for flat contexts) ------------------------------
    def has_instance(self, name: str) -> bool:
        if name in self.instances:
            return True
        return bool(self._match_scoped(name))

    def has_signal(self, name: str) -> bool:
        candidates = _signal_candidates(name)
        if not candidates:
            return False
        for candidate in candidates:
            if candidate in self.ports or candidate in self.signals:
                return True
        if self.scoped_signals:
            for candidate in candidates:
                if "/" in candidate:
                    scope, _, leaf = candidate.rpartition("/")
                    entry = self.scoped_signals.get(scope) or {}
                    leaf_base = leaf.split("[", 1)[0]
                    if leaf in entry or leaf_base in entry:
                        return True
                base = candidate.split("[", 1)[0]
                for scope in sorted(self.scoped_signals):
                    entry = self.scoped_signals[scope]
                    if candidate in entry or base in entry:
                        return True
        if self.ports_by_module:
            # A signal may be a port of a non-root block (the flat view only
            # keeps root ports). Only bare names are checked here so a
            # hierarchical path cannot resolve to an unrelated port.
            for candidate in candidates:
                if "/" in candidate or "." in candidate:
                    continue
                for ports in self.ports_by_module.values():
                    if candidate in ports:
                        return True
        return False

    def domain_instances(self, elements: List[str]) -> List[Instance]:
        found: List[Instance] = []
        for element in elements:
            inst = self.instances.get(element)
            if inst is not None:
                found.append(inst)
                continue
            for path in self._match_scoped(element):
                found.append(self.scoped_instances[path])
        return found

    # -- scope-aware helpers ------------------------------------------------
    def resolve(self, scope: str, name: str) -> Optional[str]:
        """Resolve *name* from *scope*, walking up parent scopes.

        Tries the exact scoped path first (``scope/name``), then each parent
        scope in turn, then the bare name, and finally the flat instance map
        so old flat contexts keep resolving. Elements are normalized before
        comparison, so UPF-style ``INST_LOOP[0].ram_instance`` resolves to the
        parser's ``.../INST_LOOP/ram_instance``. Returns the resolved path or
        ``None``.
        """
        target = _normalize_element(name)
        if not target:
            return None
        current = _normalize_element(scope)
        while current:
            candidate = f"{current}/{target}"
            hit = self._scoped_exact(candidate)
            if hit is not None:
                return hit
            current = current.rsplit("/", 1)[0] if "/" in current else ""
        hit = self._scoped_exact(target)
        if hit is not None:
            return hit
        if target in self.instances:
            return target
        return None

    def _scoped_exact(self, normalized: str) -> Optional[str]:
        for path in sorted(self.scoped_instances):
            if _normalize_element(path) == normalized:
                return path
        return None

    def _match_scoped(self, name: str) -> List[str]:
        """Scoped paths matching a UPF-style element name (sorted).

        An exact path wins; otherwise a hierarchical name matches by suffix
        (``u_cpu/u_alu`` -> ``soc_top/u_cpu/u_alu``) and a bare name matches
        the instance leaf. Dots and array indices are normalized away, so
        ``INST_LOOP[0].ram_instance`` matches the collapsed generate scope.
        Deterministic by construction.
        """
        if not name or not self.scoped_instances:
            return []
        if name in self.scoped_instances:
            return [name]
        target = _normalize_element(name)
        if not target:
            return []
        matches: List[str] = []
        for path in sorted(self.scoped_instances):
            normalized = _normalize_element(path)
            if normalized == target or normalized.endswith("/" + target):
                matches.append(path)
        return matches

    # -- serialization ------------------------------------------------------
    def to_dict(self) -> dict:
        data = {
            "instances": {n: {"module": i.module, "sequential": i.sequential}
                          for n, i in self.instances.items()},
            "ports": self.ports,
            "signals": self.signals,
            "pg_pins": self.pg_pins,
        }
        # New keys only when populated, so flat contexts serialize exactly as
        # before and old consumers are unaffected.
        if self.scoped_instances:
            data["scoped_instances"] = {
                path: {"module": i.module, "sequential": i.sequential}
                for path, i in sorted(self.scoped_instances.items())
            }
        if self.children:
            data["children"] = {k: list(v)
                                for k, v in sorted(self.children.items())}
        if self.ports_by_module:
            data["ports_by_module"] = {k: list(v) for k, v in
                                       sorted(self.ports_by_module.items())}
        if self.scoped_signals:
            data["scoped_signals"] = {
                scope: {sig: dict(conn) for sig, conn in sorted(sigs.items())}
                for scope, sigs in sorted(self.scoped_signals.items())
            }
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "DesignContext":
        data = data or {}
        instances = {
            name: _instance_from_spec(name, spec)
            for name, spec in (data.get("instances") or {}).items()
        }
        scoped_instances = {
            path: _instance_from_spec(path.rsplit("/", 1)[-1], spec)
            for path, spec in (data.get("scoped_instances") or {}).items()
        }
        scoped_signals = {
            scope: {sig: dict(conn) for sig, conn in (sigs or {}).items()}
            for scope, sigs in (data.get("scoped_signals") or {}).items()
        }
        return cls(
            instances=instances,
            ports=list(data.get("ports") or []),
            signals=dict(data.get("signals") or {}),
            pg_pins={k: list(v) for k, v in (data.get("pg_pins") or {}).items()},
            scoped_instances=scoped_instances,
            children={k: list(v) for k, v in
                      (data.get("children") or {}).items()},
            ports_by_module={k: list(v) for k, v in
                             (data.get("ports_by_module") or {}).items()},
            scoped_signals=scoped_signals,
        )

    @classmethod
    def load(cls, path: str | Path) -> "DesignContext":
        p = Path(path)
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return cls.from_dict(data)


def load_optional(path: Optional[str]) -> Optional[DesignContext]:
    """Load a design context if a path was supplied, else None."""
    if not path:
        return None
    return DesignContext.load(path)


__all__ = ["DesignContext", "Instance", "load_optional"]
