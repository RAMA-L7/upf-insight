"""Power-domain relations - the canonical domain relationship graph.

Derives a deterministic, evidence-backed view of how power domains relate to
each other from the SAME :class:`PowerIntentModel` that the validator,
generator, diff, gate, CLI and UI consume. There is no second model: the
relation graph is computed from the canonical model and carries provenance
(declared lines / files) wherever the model knows it.

What is derived
---------------
- Domain type: SWITCHABLE (a switch drives the domain's supply - directly, or
  through ``connect_supply_net`` wiring followed by scoped supply identity),
  ALWAYS_ON (only from explicit evidence: ``set_port_attributes ... always_on
  true`` on the domain or one of its supplies, or a parent/mapped supply that
  is always-on), UNKNOWN otherwise. Neither type is ever inferred from a name
  or from the mere absence of a switch.
- Domain-to-domain relations: each cell carries the relationship kinds
  (isolation, level shifter, retention dependency, supply relation, switch
  relation, control dependency) plus provenance (line + file) from the
  underlying strategies/switches/supplies.
- A deterministic N x N matrix over the sorted domain names.

The UI must never infer relationships the engine does not know: every cell
here is derived from model objects that already exist.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .power_model import (
    PowerIntentModel,
    PowerDomain,
    PowerSwitch,
    resolve_scoped_key,
    scope_norm as _scope_norm,
)


@dataclass
class RelationEvidence:
    """One piece of evidence behind a domain relation."""

    kind: str          # isolation | level_shift | retention | supply | switch | control
    detail: str        # e.g. "set_isolation isol_core on core"
    line: Optional[int] = None
    file: Optional[str] = None

    def to_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail,
                "line": self.line, "file": self.file}


@dataclass
class DomainRelation:
    """A directed relation from_domain -> to_domain."""

    from_domain: str
    to_domain: str
    kinds: List[str] = field(default_factory=list)
    evidence: List[RelationEvidence] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Compact matrix label: ISO, LS, ISO+LS, RET, SUPPLY, SWITCH, ..."""
        if not self.kinds:
            return "UNKNOWN"
        m = {"isolation": "ISO", "level_shift": "LS", "retention": "RET",
             "supply": "SUP", "switch": "SW", "control": "CTRL"}
        parts = [m.get(k, k.upper()) for k in self.kinds]
        # keep a stable, compact order: ISO/LS first, then the rest sorted
        order = {"ISO": 0, "LS": 1}
        parts.sort(key=lambda p: (order.get(p, 9), p))
        return "+".join(parts)

    def to_dict(self) -> dict:
        return {
            "from_domain": self.from_domain,
            "to_domain": self.to_domain,
            "kinds": sorted(set(self.kinds)),
            "label": self.label,
            "evidence": [e.to_dict() for e in self.evidence],
        }


@dataclass
class DomainInfo:
    """One domain with its derived type and related domains."""

    name: str
    type: str                 # SWITCHABLE | ALWAYS_ON | UNKNOWN
    scope: str = "."
    elements: List[str] = field(default_factory=list)
    primary_power: Optional[str] = None
    primary_ground: Optional[str] = None
    switch: Optional[str] = None
    related: List[str] = field(default_factory=list)
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "type": self.type,
            "scope": self.scope,
            "elements": self.elements,
            "primary_power": self.primary_power,
            "primary_ground": self.primary_ground,
            "switch": self.switch,
            "related": sorted(self.related),
            "declared_line": self.declared_line,
            "declared_file": self.declared_file,
        }


@dataclass
class DomainRelations:
    """The full derived relation graph for one design.

    Three separate views of the SAME canonical model:
    - ``matrix`` / ``relations``: actual cross-domain interactions only
      (isolation, level shift, retention, switch, control). Sharing a supply
      is NOT a domain interaction and never appears here.
    - ``supply_sharing``: supply -> [domains] powered by it (a separate
      network view, never a cell in the matrix).
    - ``hierarchy``: UPF file / scope ownership per domain for hierarchical
      designs (flat designs carry a single file with the top scope).
    """

    architecture: str = "FLAT"      # FLAT | HIERARCHICAL | UNKNOWN
    domains: List[DomainInfo] = field(default_factory=list)
    relations: List[DomainRelation] = field(default_factory=list)
    matrix: Dict[str, Dict[str, str]] = field(default_factory=dict)  # [from][to] -> label
    supply_sharing: Dict[str, List[str]] = field(default_factory=dict)  # supply -> [domains]
    hierarchy: List[dict] = field(default_factory=list)             # domain ownership rows
    files: List[str] = field(default_factory=list)                   # UPF files seen
    supply_maps: List[dict] = field(default_factory=list)           # load_upf -supply maps

    def to_dict(self) -> dict:
        return {
            "architecture": self.architecture,
            "domains": [d.to_dict() for d in self.domains],
            "relations": [r.to_dict() for r in self.relations],
            "matrix": self.matrix,
            "supply_sharing": self.supply_sharing,
            "hierarchy": self.hierarchy,
            "files": sorted(self.files),
            "supply_maps": self.supply_maps,
        }


def _resolve_file(model: PowerIntentModel, line: Optional[int],
                  obj_file: Optional[str] = None) -> Optional[str]:
    """File provenance for a declared line.

    Prefers the file recorded on the model object itself (the builder records
    ``declared_file`` from the authoritative command stream - unambiguous even
    when multiple files share a line number). Falls back to the provenance
    index only when it resolves to exactly one file; ambiguous multi-file
    lines return None rather than an invented file.
    """
    if obj_file:
        return obj_file
    if line is None:
        return None
    files = model.files_for_line(line)
    return files[0] if len(files) == 1 else None


def _supply_identity(model: PowerIntentModel, scope: Optional[str],
                     name: Optional[str]) -> Optional[str]:
    """Canonical scoped identity of a supply reference.

    A declared supply resolves through the shared scope-aware lookup
    (:func:`upf_insight.model.power_model.resolve_scoped_key`), which tries
    ``a/b`` and ``/a/b`` symmetrically - so a reference written without the
    leading slash reaches a declaration stored with it. The identity is the
    resolved key with the scope spelling normalized, so equal objects always
    compare equal as strings.

    An unqualified name is looked up in the reference scope, then each parent
    scope, mirroring UPF scoping. A same-named supply declared in a sibling or
    child scope is never a candidate, so repeated block instances stay
    distinct. Undeclared names keep their exact scoped form.
    """
    if not name:
        return None
    n = name.strip().strip("/")
    if not n:
        return None
    for table in (model.supply_nets, model.supply_ports, model.supply_sets):
        key = resolve_scoped_key(table, name, scope)
        if key is not None:
            return _scope_norm(key)
    if "/" in n:
        return _scope_norm(n)
    s = _scope_norm(scope)
    return f"{s}/{n}" if s else n


def _domain_power(model: PowerIntentModel, domain: PowerDomain) -> Optional[str]:
    """Resolve the domain's primary power net. The model stores either a raw
    net name (set_domain_supply_net -primary_power_net) or a supply-set name
    (create_power_domain -primary_supply_set); resolve the latter through the
    model's supply sets so relations always carry the real net."""
    d = domain.primary_supply_sets or {}
    if "primary_power_net" in d:
        return d["primary_power_net"]
    if "primary" in d:
        key = resolve_scoped_key(model.supply_sets, d["primary"], domain.scope)
        ss = model.supply_sets.get(key) if key else None
        if ss is None:
            ss = model.supply_sets.get(d["primary"])
        if ss is not None:
            return ss.functions.get("power") or ss.functions.get("primary_power_net")
        return d["primary"]
    return d.get("power")


def _domain_ground(model: PowerIntentModel, domain: PowerDomain) -> Optional[str]:
    d = domain.primary_supply_sets or {}
    if "primary_ground_net" in d:
        return d["primary_ground_net"]
    if "primary" in d:
        key = resolve_scoped_key(model.supply_sets, d["primary"], domain.scope)
        ss = model.supply_sets.get(key) if key else None
        if ss is None:
            ss = model.supply_sets.get(d["primary"])
        if ss is not None:
            return ss.functions.get("ground") or ss.functions.get("primary_ground_net")
    return d.get("ground")


#: Bound on each supply-connectivity walk: at most this many distinct supply
#: identities are visited. The wiring graph is finite, so the bound only
#: guards against pathological input.
_MAX_SUPPLY_HOPS = 256


class _SupplyGraph:
    """Scoped supply connectivity and always-on evidence, derived once.

    Nodes are canonical supply identities (see :func:`_supply_identity`), so
    ``exePipe3/VDD`` and ``/exePipe3/VDD`` are one node. Two relations are
    kept apart because they mean different things:

    * **connectivity** (``connect_supply_net`` targets, supply-set functions,
      ``load_upf -supply`` maps) - supplies wired to the same rail. Traversed
      undirected: the command asserts a connection, not an electrical
      direction.
    * **always-on evidence** - only explicit declarations: ``always_on true``
      port attributes and the parent half of a supply map. It is never
      propagated through switch connectivity: a switch output is by
      definition gated, so the input being always-on says nothing about it.
    """

    def __init__(self, model: PowerIntentModel) -> None:
        self.model = model
        self.adjacency: Dict[str, set] = {}
        #: switch-output identity -> sorted switch keys producing it
        self.switch_outputs: Dict[str, List[str]] = {}
        #: identities proven always-on (attribute targets + parent supply maps)
        self.always_on: set = set()
        self._build_connectivity()
        self._build_always_on()

    # -- connectivity -------------------------------------------------------
    def _edge(self, a: Optional[str], b: Optional[str]) -> None:
        if not a or not b:
            return
        self.adjacency.setdefault(a, set()).add(b)
        self.adjacency.setdefault(b, set()).add(a)

    def _build_connectivity(self) -> None:
        model = self.model
        for key in sorted(model.supply_nets):
            net = model.supply_nets[key]
            src = _supply_identity(model, net.scope, key)
            # connected_keys is the scoped view of the same connections; the
            # bare-name view is only a fallback for models built before it.
            for target in (net.connected_keys or net.connected_to):
                t = target.strip("{}")
                if t.startswith("net "):
                    t = t.split()[1]
                self._edge(src, _supply_identity(model, net.scope, t))
        for key in sorted(model.supply_sets):
            ss = model.supply_sets[key]
            src = _supply_identity(model, ss.scope, key)
            for role in sorted(ss.functions):
                self._edge(src, _supply_identity(model, ss.scope,
                                                 ss.functions[role]))
        for entry in model.supply_maps:
            local, parent = entry.get("local"), entry.get("parent")
            if not local or not parent:
                continue
            self._edge(
                _supply_identity(model, entry.get("local_scope")
                                 or entry.get("scope"), local),
                _supply_identity(model, entry.get("scope"), parent))
        for key in sorted(model.switches):
            sw = model.switches[key]
            if not sw.output_supply:
                continue
            ident = _supply_identity(model, sw.scope, sw.output_supply)
            if ident:
                self.switch_outputs.setdefault(ident, []).append(key)
        for keys in self.switch_outputs.values():
            keys.sort()

    # -- always-on evidence -------------------------------------------------
    def _build_always_on(self) -> None:
        model = self.model
        base: set = set()
        # Scope-aware records carry the scope the attribute was issued in, so
        # a target resolves exactly as the file meant it.
        for rec in model.port_attribute_records:
            attr = str(rec.get("attribute") or "").replace(
                "{", " ").replace("}", " ").lower()
            if not ("always_on" in attr and "true" in attr):
                continue
            scope = rec.get("scope") or "."
            for target in rec.get("targets") or []:
                ident = _supply_identity(model, scope, target)
                if ident:
                    base.add(ident)
                # A domain target is not a supply: key it the way domains are
                # keyed so the domain-name check below can match it.
                s = _scope_norm(scope)
                t = target.strip().strip("/")
                base.add(f"{s}/{t}" if s else t)
        # Legacy name -> attribute view (scope lost): kept so a design that
        # only populated this view keeps its historical always-on verdict.
        for name, attrs in model.port_attributes.items():
            joined = " ".join(attrs).replace("{", " ").replace("}", " ").lower()
            if "always_on" in joined and "true" in joined:
                base.add(_scope_norm(name))
        # Supply maps: the child supply is driven from the parent supply, so
        # an always-on parent proves the local supply always-on (one way only:
        # the local rail being always-on says nothing about its parent).
        changed = True
        closed = set(base)
        while changed:
            changed = False
            for entry in model.supply_maps:
                local, parent = entry.get("local"), entry.get("parent")
                if not local or not parent:
                    continue
                p = _supply_identity(model, entry.get("scope"), parent)
                l = _supply_identity(model, entry.get("local_scope")
                                     or entry.get("scope"), local)
                if p in closed and l and l not in closed:
                    closed.add(l)
                    changed = True
        self.always_on = closed

    # -- queries ------------------------------------------------------------
    def direct_switch(self, domain: PowerDomain) -> Optional[PowerSwitch]:
        """A switch whose output IS the domain's primary power (exact identity)."""
        power = _domain_power(self.model, domain)
        if not power:
            return None
        ident = _supply_identity(self.model, domain.scope, power)
        keys = self.switch_outputs.get(ident) if ident else None
        return self.model.switches[keys[0]] if keys else None

    def _reaches(self, start: str, goal: str,
                 blocked: Optional[str]) -> Optional[int]:
        """Hop count from ``start`` to ``goal``, never crossing ``blocked``.

        Breadth-first over a visited set, so cyclic wiring terminates and the
        result is independent of dict order. ``blocked`` is the switch's own
        input: a path that goes output -> input only proves the two rails are
        shorted, not that the switch drives the goal.
        """
        if start == goal:
            return 0
        seen = {start}
        queue = deque([(start, 0)])
        while queue:
            cur, hops = queue.popleft()
            for nxt in sorted(self.adjacency.get(cur, ())):
                if nxt in seen or (blocked is not None and nxt == blocked):
                    continue
                if len(seen) >= _MAX_SUPPLY_HOPS:
                    return None
                if nxt == goal:
                    return hops + 1
                seen.add(nxt)
                queue.append((nxt, hops + 1))
        return None

    def driving_switch(self, domain: PowerDomain) -> Optional[tuple]:
        """``(switch, hops)`` for the switch that actually drives the domain.

        A switch is credited only from wiring evidence: the domain's power is
        reachable from the switch output without crossing back through the
        switch input. Nearest wins; ties break on the sorted switch name, so
        the answer is deterministic. Never matched by name similarity.
        """
        model = self.model
        power = _domain_power(model, domain)
        if not power:
            return None
        goal = _supply_identity(model, domain.scope, power)
        if not goal:
            return None
        direct = self.direct_switch(domain)
        if direct is not None:
            return direct, 0
        best: Optional[tuple] = None  # (hops, switch key)
        for sw_key in sorted(model.switches):
            sw = model.switches[sw_key]
            if not sw.output_supply:
                continue
            out = _supply_identity(model, sw.scope, sw.output_supply)
            if not out:
                continue
            blocked = (_supply_identity(model, sw.scope, sw.input_supply)
                       if sw.input_supply else None)
            hops = self._reaches(out, goal, blocked)
            if hops is None:
                continue
            cand = (hops, sw_key)
            if best is None or cand < best:
                best = cand
        return (model.switches[best[1]], best[0]) if best else None

    def is_always_on(self, domain: PowerDomain) -> bool:
        """Explicit always-on evidence for the domain, its supplies, elements."""
        model = self.model
        scope = _scope_norm(domain.scope)
        scoped_dom = f"{scope}/{domain.name}" if scope else domain.name
        targets = {scoped_dom}
        # The bare domain name is only a target when it is unambiguous: with
        # two same-named domains in sibling scopes a bare attribute cannot say
        # which one it marks.
        if sum(1 for k in model.domains
               if k.rsplit("/", 1)[-1] == domain.name) <= 1:
            targets.add(_scope_norm(domain.name))
        power = _domain_power(model, domain)
        if power:
            targets.add(_supply_identity(model, domain.scope, power))
        primary = (domain.primary_supply_sets or {}).get("primary")
        if primary:
            targets.add(_supply_identity(model, domain.scope, primary))
            targets.add(_scope_norm(primary))
        targets.discard("")
        if targets & self.always_on:
            return True
        # Every element explicitly marked always-on is also a proof.
        elements = set(domain.elements or [])
        if elements:
            marked = {e for e in elements if _scope_norm(e) in self.always_on}
            if marked == elements:
                return True
        return False


def _domain_switch(model: PowerIntentModel, domain: PowerDomain,
                   graph: Optional[_SupplyGraph] = None) -> Optional[PowerSwitch]:
    """The power switch that drives this domain's primary power, if any.

    Matched by scoped supply identity - ``exePipe3/VDD`` and
    ``/exePipe3/VDD`` are the same object - and by following the supply
    connectivity graph when the domain power is not itself a switch output
    (a switch output wired to the domain's port through
    ``connect_supply_net``). Never matched by name similarity: a switch is
    credited only from wiring evidence.
    """
    hit = (graph or _SupplyGraph(model)).driving_switch(domain)
    return hit[0] if hit else None


def _domain_type(model: PowerIntentModel, domain: PowerDomain,
                 domain_switch: Optional[PowerSwitch],
                 graph: Optional[_SupplyGraph] = None) -> str:
    """SWITCHABLE / ALWAYS_ON / UNKNOWN - never inferred from switch absence.

    Precedence is evidence strength, not convenience: a switch output that IS
    the domain's power is direct proof of SWITCHABLE; an explicit always-on
    declaration outranks a switch merely reachable through wiring (the flat
    fixtures wire a switch output back to its input, which must not make the
    input's domains switchable); reachable wiring is the last positive proof.
    """
    graph = graph or _SupplyGraph(model)
    if domain_switch is not None and graph.direct_switch(domain) is not None:
        return "SWITCHABLE"
    if graph.is_always_on(domain):
        return "ALWAYS_ON"
    if domain_switch is not None:
        return "SWITCHABLE"
    return "UNKNOWN"


def derive_domain_relations(model: Optional[PowerIntentModel]) -> DomainRelations:
    """Derive the canonical domain relation graph from the power-intent model.

    Deterministic: domains, relations, and matrix axes are sorted; every
    relation carries at least one piece of provenance when the model knows it.
    """
    if model is None:
        return DomainRelations()

    # Architecture: hierarchy events / multi-file load -> HIERARCHICAL
    has_hierarchy = bool(model.hierarchy_events) or len(model.load_upf_events) > 0
    architecture = "HIERARCHICAL" if has_hierarchy else "FLAT"

    # The file-aware index is keyed by file, so every input file appears
    # exactly once; sorting keeps the output deterministic.
    files: List[str] = sorted(model.record_locations)

    domains: List[DomainInfo] = []
    domain_by_name: Dict[str, DomainInfo] = {}
    domain_obj_by_name: Dict[str, PowerDomain] = {}
    # Connectivity / always-on evidence is derived once: the per-domain checks
    # only query this graph, so the cost stays linear in the design size.
    supply_graph = _SupplyGraph(model)
    for name in sorted(model.domains):
        d = model.domains[name]
        sw = _domain_switch(model, d, supply_graph)
        dtype = _domain_type(model, d, sw, supply_graph)
        info = DomainInfo(
            name=name,
            type=dtype,
            scope=d.scope,
            elements=list(d.elements),
            primary_power=_domain_power(model, d),
            primary_ground=_domain_ground(model, d),
            # The switch column describes the *classification*: an always-on
            # domain may be wired near a switch without being gated by it.
            switch=sw.name if (sw is not None and dtype == "SWITCHABLE") else None,
            declared_line=d.declared_line,
            declared_file=_resolve_file(model, d.declared_line, d.declared_file),
        )
        domains.append(info)
        domain_by_name[name] = info
        domain_obj_by_name[name] = d

    # Relation accumulator: (from, to) -> DomainRelation
    rel_map: Dict[tuple, DomainRelation] = {}

    def _add_relation(from_d: str, to_d: str, kind: str, detail: str,
                      line: Optional[int] = None,
                      obj_file: Optional[str] = None) -> None:
        if from_d == to_d or from_d not in domain_by_name or to_d not in domain_by_name:
            return
        key = (from_d, to_d)
        rel = rel_map.setdefault(key, DomainRelation(from_d, to_d))
        if kind not in rel.kinds:
            rel.kinds.append(kind)
        rel.evidence.append(RelationEvidence(kind, detail, line,
                                             _resolve_file(model, line, obj_file)))

    # 1) Switch relations: source domain (input supply owner) -> gated domain.
    for sw_name in sorted(model.switches):
        sw = model.switches[sw_name]
        owner = _supply_domain(model, domain_obj_by_name, sw.output_supply,
                               getattr(sw, "scope", None))
        if owner is None:
            continue
        # who owns the input supply?
        src = _supply_domain(model, domain_obj_by_name, sw.input_supply,
                             getattr(sw, "scope", None))
        if src is not None:
            _add_relation(src, owner, "switch",
                          f"power switch {sw_name}: {sw.input_supply} -> {sw.output_supply}",
                          sw.declared_line, sw.declared_file)
            # an always-on domain that owns the input supply is the proven
            # anchor; record it explicitly against the gated domain.
            if domain_by_name[src].type == "ALWAYS_ON" and src != owner:
                _add_relation(src, owner, "switch",
                              f"power switch {sw_name} gates {owner} from always-on {src}",
                              sw.declared_line, sw.declared_file)
        else:
            # Input supply is not owned by any domain (e.g. a top-level port):
            # the gated domain depends on the always-on infrastructure, so
            # record the relation against every always-on anchor - the AON
            # domain is the only candidate source for a gating supply.
            for dname, d in domain_by_name.items():
                if d.type == "ALWAYS_ON" and dname != owner:
                    _add_relation(dname, owner, "switch",
                                  f"power switch {sw_name} gates {owner}",
                                  sw.declared_line, sw.declared_file)

    def _resolve_domain(ref: str, scope: Optional[str] = None) -> Optional[str]:
        """Map a strategy's domain reference to its scoped model key.

        Strategies record the bare domain name ('core_a'); the model keys
        domains with their scope ('core_a/core_a'). The strategy's own scope
        is tried first, then an exact key, then a bare name only when unique -
        two same-named domains in sibling scopes never cross-resolve."""
        if not ref:
            return None
        if ref in domain_by_name:
            return ref
        s = _scope_norm(scope)
        if s:
            cand = f"{s}/{ref}"
            if cand in domain_by_name:
                return cand
        bare = [k for k in domain_by_name if k.split("/")[-1] == ref]
        if len(bare) == 1:
            return bare[0]
        return None

    # 2) Isolation relations: a strategy on a domain that clamps to a supply
    #    owned by another domain is evidence of that boundary.
    for iso in sorted(model.isolation, key=lambda x: (x.declared_line or 0, x.domain)):
        dom = _resolve_domain(iso.domain, getattr(iso, "scope", None))
        if dom is None:
            continue
        owner = _supply_domain(model, domain_obj_by_name, iso.isolation_supply,
                               getattr(iso, "scope", None))
        if owner is not None and owner != dom:
            _add_relation(dom, owner, "isolation",
                          f"set_isolation on {dom} clamps via {iso.isolation_supply}",
                          iso.declared_line, iso.declared_file)

    # 3) Level shifter relations: a shifter on a domain whose supply differs
    #    from another domain's is evidence of a level-shift boundary.
    for ls in sorted(model.level_shifters, key=lambda x: (x.declared_line or 0, x.domain)):
        dom = _resolve_domain(ls.domain, getattr(ls, "scope", None))
        if dom is None:
            continue
        p1 = domain_by_name[dom].primary_power
        p1_id = _supply_identity(model, domain_by_name[dom].scope, p1)
        for other in domain_by_name:
            if other == dom:
                continue
            p2 = domain_by_name[other].primary_power
            p2_id = _supply_identity(model, domain_by_name[other].scope, p2)
            if p1 and p2 and p1_id != p2_id:
                _add_relation(dom, other, "level_shift",
                              f"set_level_shifter on {dom} ({ls.rule}) between {p1} and {p2}",
                              ls.declared_line, ls.declared_file)

    # 4) Retention dependency: a domain retaining via an always-on supply
    #    depends on the domain that owns that supply.
    for ret in sorted(model.retentions, key=lambda x: (x.declared_line or 0, x.domain)):
        dom = _resolve_domain(ret.domain, getattr(ret, "scope", None))
        if dom is None:
            continue
        owner = _supply_domain(model, domain_obj_by_name, ret.retention_supply,
                               getattr(ret, "scope", None))
        if owner is not None and owner != dom:
            _add_relation(dom, owner, "retention",
                          f"set_retention on {dom} retains via {ret.retention_supply}",
                          ret.declared_line, ret.declared_file)

    # 5) Supply SHARING is a separate view, never a domain interaction: two
    #    domains powered by the same net do not imply a crossing. Populate the
    #    supply_sharing map and add the shared ground (VSS) net as well.
    #    Supplies are keyed by scoped identity so a `vdd` in two block
    #    instances stays two entries (flat designs are unchanged: scope '.').
    power_owners: Dict[str, List[str]] = {}
    for d in domains:
        for net in (d.primary_power, d.primary_ground):
            if net:
                ident = _supply_identity(model, d.scope, net)
                power_owners.setdefault(ident, []).append(d.name)
    supply_sharing = {net: sorted(set(owners)) for net, owners in sorted(power_owners.items())}

    # 6) Control dependency: a switch whose control port lives inside another
    #    domain makes the gated domain depend on that domain.
    for sw_name in sorted(model.switches):
        sw = model.switches[sw_name]
        if not sw.control_port:
            continue
        owner = _supply_domain(model, domain_obj_by_name, sw.output_supply,
                               getattr(sw, "scope", None))
        if owner is None:
            continue
        for dname, d in domain_by_name.items():
            if dname == owner:
                continue
            if any(sw.control_port.startswith(el) or el in sw.control_port
                   for el in d.elements):
                _add_relation(owner, dname, "control",
                              f"switch {sw_name} control {sw.control_port} lives in {dname}",
                              sw.declared_line, sw.declared_file)

    # Build deterministic relations + matrix. Only cross-domain interactions
    # appear; cells without evidence stay "-" (an empty cell is honest - it
    # means no proven interaction, NOT an invented "UNKNOWN" relationship).
    relations = [rel_map[k] for k in sorted(rel_map)]
    names = [d.name for d in domains]
    matrix: Dict[str, Dict[str, str]] = {}
    for f in names:
        row: Dict[str, str] = {}
        for t in names:
            row[t] = "-" if f == t else ""
        matrix[f] = row
    for rel in relations:
        matrix[rel.from_domain][rel.to_domain] = rel.label

    # related domains per domain (interaction only, not supply sharing)
    for rel in relations:
        if rel.from_domain in domain_by_name and rel.to_domain not in domain_by_name[rel.from_domain].related:
            domain_by_name[rel.from_domain].related.append(rel.to_domain)
        if rel.to_domain in domain_by_name and rel.from_domain not in domain_by_name[rel.to_domain].related:
            domain_by_name[rel.to_domain].related.append(rel.from_domain)

    hierarchy = _hierarchy_ownership(model, domain_by_name)

    return DomainRelations(
        architecture=architecture,
        domains=domains,
        relations=relations,
        matrix=matrix,
        supply_sharing=supply_sharing,
        hierarchy=hierarchy,
        files=files,
        supply_maps=model.supply_maps,
    )


def _hierarchy_ownership(model: PowerIntentModel,
                         domain_by_name: Dict[str, DomainInfo]) -> List[dict]:
    """Domain -> UPF file / scope / owner mapping.

    For flat designs every domain belongs to the top scope of its declaring
    file. For hierarchical designs the scope path (e.g. ``top.core_a``) names
    the owning RTL instance, and the load_upf events tell us which file each
    scope came from.
    """
    rows: List[dict] = []
    # scope -> file, from load_upf events (set_scope X; load_upf X.upf). The
    # declaring file of the load command is authoritative for the child scope;
    # the loaded child UPF owns the domains defined within that scope.
    scope_file: Dict[str, str] = {}
    for ev in model.load_upf_events:
        ev_scope = ev.get("scope", ".")
        ev_file = ev.get("loaded")
        if ev_file:
            scope_file[ev_scope] = ev_file
    for d in domain_by_name.values():
        scope = d.scope or "."
        owner = _owner_from_scope(scope, model.design_top)
        upf_file = scope_file.get(scope) or scope_file.get(owner) or d.declared_file
        rows.append({
            "domain": d.name,
            "scope": scope,
            "owner": owner,
            "upf_file": _display_name(upf_file) if upf_file else
                       ("top.upf" if architecture_hint(model) else None),
            "declared_line": d.declared_line,
            "declared_file": _display_name(d.declared_file),
        })
    return rows


def _display_name(path: Optional[str]) -> Optional[str]:
    """Basename for file provenance - portable, never machine-specific."""
    if not path:
        return path
    return path.replace("\\", "/").split("/")[-1]


def architecture_hint(model: PowerIntentModel) -> bool:
    """True when the model carries hierarchy events (multi-file composition)."""
    return bool(model.hierarchy_events) or len(model.load_upf_events) > 0


def _owner_from_scope(scope: str, design_top: Optional[str]) -> str:
    """First path component of the scope (e.g. ``top.core_a`` -> ``core_a``),
    falling back to the design top when the scope is the root."""
    cleaned = scope.strip().strip("/")
    if not cleaned or cleaned == ".":
        return design_top or "top"
    parts = [p for p in cleaned.split("/") if p]
    return parts[-1] if len(parts) > 1 else parts[0]


def _supply_domain(model: PowerIntentModel, domain_obj_by_name: Dict[str, object],
                   supply: Optional[str],
                   scope: Optional[str] = None) -> Optional[str]:
    """Return the domain whose primary power net matches ``supply`` (or whose
    name is a suffix of the supply, e.g. switch output ``vdd_core_gated``).

    ``scope`` is the scope the reference appears in (e.g. the switch's own
    scope): the net is resolved as ``<scope>/<supply>`` first so two child
    scopes with same-named supplies (``core_a/vdd_core_sw`` vs
    ``core_b/vdd_core_sw``) map to their own domains, never to the first
    domain that happens to match. Returns None when unresolvable - the caller
    records nothing in that case."""
    if not supply:
        return None
    # Resolve the supply to a fully-qualified name inside the reference scope
    # (e.g. core_a/vdd_core_sw) and match it against each domain's own
    # fully-qualified power/ground/net. Same-named supplies in sibling scopes
    # are disambiguated by scope only when the bare name is ambiguous; a
    # unique bare-name match (including cross-scope references like a
    # strategy in core_a clamping via sram's vdd_sram) resolves directly.
    scoped = None
    if scope and scope not in (".", ""):
        scoped = scope.rstrip("/") + "/" + supply
    # Scoped identity first: a supply inherited from a parent scope resolves to
    # the same identity from the child, while a same-named supply declared in a
    # sibling scope stays distinct.
    target_id = _supply_identity(model, scope, supply)
    if target_id is not None:
        for name, d in domain_obj_by_name.items():
            pp = _domain_power(model, d)
            if pp and _supply_identity(model, getattr(d, "scope", "."),
                                       pp) == target_id:
                return name
    bare_matches: List[str] = []
    for name, d in domain_obj_by_name.items():
        pp = _domain_power(model, d)
        if not pp:
            continue
        dom_scope = (getattr(d, "scope", ".") or ".").rstrip("/")
        dom_qualified = f"{dom_scope}/{pp}" if dom_scope not in (".", "") else pp
        if scoped and (scoped == dom_qualified or scoped == name):
            return name  # exact scope-qualified match wins
        if supply in (pp, d.name) and "/" not in pp:
            bare_matches.append(name)
        elif supply == dom_qualified and "/" not in supply:
            bare_matches.append(name)
    if len(bare_matches) == 1:
        return bare_matches[0]
    if len(bare_matches) > 1 and scope:
        for name in bare_matches:
            d = domain_obj_by_name[name]
            dom_scope = (getattr(d, "scope", ".") or ".").rstrip("/")
            if dom_scope == scope.rstrip("/"):
                return name
    if bare_matches:
        # Multiple owners in distinct scopes with no scope match: ambiguous,
        # do not guess (flat designs all live in '.', so they keep the old
        # first-match behavior).
        scopes = {(getattr(domain_obj_by_name[n], "scope", ".") or ".").rstrip("/")
                  for n in bare_matches}
        return bare_matches[0] if len(scopes) == 1 else None
    # Cross-scope fallback: a strategy in one scope may reference a supply
    # declared in another scope (e.g. core_a's isolation clamps via sram's
    # vdd_sram). Resolve through the model's supply tables; a unique owner
    # is accepted only when unambiguous.
    cross: List[str] = []
    for name, d in domain_obj_by_name.items():
        pp = _domain_power(model, d)
        if pp and supply == pp:
            cross.append(name)
    if len(cross) == 1:
        return cross[0]
    if len(cross) > 1 and scope:
        for name in cross:
            dom_scope = (getattr(domain_obj_by_name[name], "scope", ".") or ".").rstrip("/")
            if dom_scope == scope.rstrip("/"):
                return name
        return None  # ambiguous across scopes - do not guess
    # Suffix fallback (e.g. switch output ``vdd_core_gated`` implies domain
    # ``core``) is scope-aware: a same-named suffix in a sibling scope must
    # never be matched just because iteration order sees it first.
    for name, d in domain_obj_by_name.items():
        if not name or "_" not in supply:
            continue
        dom_scope = (getattr(d, "scope", ".") or ".").rstrip("/")
        if supply.endswith("_" + name) or supply == name:
            if not scope or dom_scope == scope.rstrip("/"):
                return name
    return None


__all__ = [
    "RelationEvidence", "DomainRelation", "DomainInfo", "DomainRelations",
    "derive_domain_relations",
]
