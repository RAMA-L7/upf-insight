"""Power State Table (PST) analyzer.

Expands and validates the power-state table of a PowerIntentModel:

- state inventory (declared vs used)
- legal-combination coverage
- transition consistency
- isolation / level-shifter policy conditioning

Produces a deterministic report; the checker's UPF-03x rules consume the same
data. Mirror of the sdc-tools `clock_relations`/`constraint_readiness` style.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ...model.power_model import PowerIntentModel, Pst


@dataclass
class PstAnalysis:
    #: Legacy single-table view: the FIRST declared PST (insertion order).
    pst_name: Optional[str] = None
    state_count: int = 0
    transitions: List[tuple] = field(default_factory=list)
    #: Aggregate across every PST (sorted by name).
    declared_supply_states: List[str] = field(default_factory=list)
    used_supply_states: List[str] = field(default_factory=list)
    unused_states: List[str] = field(default_factory=list)
    undeclared_states: List[str] = field(default_factory=list)
    coverage_note: str = ""
    #: Every PST, sorted by name: name, state_count, used/unused/undeclared
    #: states, transitions and that table's own coverage note.
    pst_names: List[str] = field(default_factory=list)
    per_pst: List[dict] = field(default_factory=list)
    cross_state_events: List[dict] = field(default_factory=list)
    supply_voltages: Dict[str, Dict[str, float]] = field(default_factory=dict)
    voltage_events: List[dict] = field(default_factory=list)
    #: Cross-table consistency events for hierarchical (top + per-block) PSTs.
    composition_events: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "pst_name": self.pst_name,
            "state_count": self.state_count,
            "declared_supply_states": self.declared_supply_states,
            "used_supply_states": self.used_supply_states,
            "unused_states": self.unused_states,
            "undeclared_states": self.undeclared_states,
            "transitions": [list(t) for t in self.transitions],
            "coverage_note": self.coverage_note,
            "cross_state_events": self.cross_state_events,
            "supply_voltages": self.supply_voltages,
            "voltage_events": self.voltage_events,
            "composition_events": self.composition_events,
            "pst_names": self.pst_names,
            "per_pst": self.per_pst,
        }


def _analyze_one_pst(pst: Pst, declared: set) -> dict:
    """Analyze a single PST against the declared supply-state names."""
    # Used states = the supply-state *values* referenced across PST rows
    # (e.g. `-state {vdd ON vss ON}` uses ON/ON).
    used = set()
    for state in pst.states:
        used.update(state.supply_states.values())
    used_states = sorted(used)
    unused = sorted(declared - used)
    undeclared = sorted(used - declared)

    if not pst.states:
        note = "PST exists but has zero states - no legal power combination declared."
    elif undeclared:
        note = f"PST references {len(undeclared)} undeclared state(s)."
    elif unused:
        note = f"{len(unused)} declared state(s) never appear in the PST."
    else:
        note = "All declared states are used by the PST."

    return {
        "name": pst.name,
        "state_count": len(pst.states),
        "used_supply_states": used_states,
        "unused_states": unused,
        "undeclared_states": undeclared,
        # JSON-friendly: the legacy ``transitions`` field keeps tuples.
        "transitions": [list(t) for t in pst.transitions],
        "coverage_note": note,
    }


def _aggregate_coverage_note(per_pst: List[dict], unused: List[str],
                            undeclared: List[str]) -> str:
    """Honest note over every table, naming each one."""
    names = ", ".join(e["name"] for e in per_pst)
    details: List[str] = []
    if undeclared:
        details.append(f"{len(undeclared)} undeclared state(s) referenced")
    if unused:
        details.append(f"{len(unused)} declared state(s) never used")
    empty = [e["name"] for e in per_pst if e["state_count"] == 0]
    if empty:
        details.append(f"zero-state PST(s): {', '.join(empty)}")
    detail = "; ".join(details) if details else "all declared states are used"
    return f"{len(per_pst)} PSTs ({names}); {detail}."


def _ordered_psts(model: PowerIntentModel) -> List[Pst]:
    """PSTs in a deterministic order: scope, name, declaration line.

    Same-named tables may exist in different scopes; the scope tiebreaker
    keeps their order stable no matter which file the loader saw first.
    """
    return sorted(
        model.psts.values(),
        key=lambda p: (_scope_norm(p.scope), p.name, p.declared_line or 0),
    )


def analyze_pst(model: PowerIntentModel) -> PstAnalysis:
    """Analyze every PST of the model and its declared supply states.

    Legacy fields (``pst_name``, ``state_count``, ``transitions``) describe the
    first declared table; ``pst_names``/``per_pst`` and the aggregate state
    lists cover all of them. A single-PST model yields exactly the historical
    values.
    """
    analysis = PstAnalysis()
    declared = {s.name for s in model.supply_states}
    analysis.declared_supply_states = sorted(declared)

    if not model.psts:
        analysis.coverage_note = "No PST found; power-state coverage cannot be verified."
        return analysis

    first: Pst = next(iter(model.psts.values()))
    analysis.pst_name = first.name
    analysis.state_count = len(first.states)
    analysis.transitions = list(first.transitions)

    # Deterministic listing; the legacy fields above stay first-declared.
    ordered = _ordered_psts(model)
    per_pst = [_analyze_one_pst(pst, declared) for pst in ordered]
    analysis.pst_names = [e["name"] for e in per_pst]
    analysis.per_pst = per_pst

    used_all = {s for e in per_pst for s in e["used_supply_states"]}
    analysis.used_supply_states = sorted(used_all)
    analysis.unused_states = sorted(declared - used_all)
    analysis.undeclared_states = sorted(used_all - declared)

    if len(per_pst) == 1:
        # Byte-for-byte the historical single-table note.
        analysis.coverage_note = per_pst[0]["coverage_note"]
    else:
        analysis.coverage_note = _aggregate_coverage_note(
            per_pst, analysis.unused_states, analysis.undeclared_states)

    analysis.cross_state_events = analyze_cross_state(model)
    analysis.supply_voltages = _supply_voltage_table(model)
    analysis.voltage_events = analyze_pst_voltages(model)
    analysis.composition_events = analyze_pst_composition(model)
    return analysis


def _value_kind(value: str) -> str:
    """Classify a supply-state value as ``ON`` / ``OFF`` / ``HIGHZ``.

    Deterministic heuristic: ``OFF`` if the name says so, ``HIGHZ`` for explicit
    tri-state tokens, otherwise assume powered (declared states are legal).
    """
    v = value.strip().lower()
    if "off" in v:
        return "OFF"
    if v in ("hiz", "highz", "high_z", "hi_z", "z") or "highz" in v or "high_z" in v:
        return "HIGHZ"
    return "ON"


# ---------------------------------------------------------------------------
# Scoped supply identity
# ---------------------------------------------------------------------------
# A supply is identified by ``(scope, name)``, not by its bare name: two child
# scopes may each declare ``vdd`` and they are different objects. These helpers
# mirror UPF's own scope resolution (child -> parent -> top) and follow the
# ``load_upf -supply`` maps that relate a child's local supply to the parent
# supply it is actually driven from.

def _scope_norm(scope: Optional[str]) -> str:
    s = (scope or "").strip().strip("/")
    return "" if s in ("", ".") else s


def _scope_spellings(scope: Optional[str]) -> List[str]:
    """Equivalent scope prefixes for a lookup.

    ``PowerIntentModel.scope_key`` keeps a leading ``/`` for absolute scopes
    (``set_scope /u_a`` -> ``/u_a/PD``), while this analyzer normalizes it
    away. Both spellings name the same scope, so a lookup must try both
    instead of silently dropping the link.
    """
    s = _scope_norm(scope)
    if not s:
        return [""]
    return [s, f"/{s}"]


def _supply_declared(model: PowerIntentModel, key: Optional[str]) -> bool:
    if not key:
        return False
    return (key in model.supply_nets or key in model.supply_sets
            or key in model.supply_ports)


def _resolve_supply_key(model: PowerIntentModel,
                        scope: Optional[str], name: str) -> Optional[str]:
    """First declared supply key for a reference, walking scope -> parent -> top.

    A same-named supply declared in a sibling or child scope is never a
    candidate: resolution only moves upward, exactly like UPF scoping.
    """
    if not name:
        return None
    n = name.strip().strip("/")
    if not n:
        return None
    if "/" in n:
        if _supply_declared(model, n):
            return n
        s = _scope_norm(scope)
        if s:
            for prefix in _scope_spellings(s):
                cand = f"{prefix}/{n}"
                if _supply_declared(model, cand):
                    return cand
        return None
    cur = _scope_norm(scope)
    while cur:
        for prefix in _scope_spellings(cur):
            cand = f"{prefix}/{n}"
            if _supply_declared(model, cand):
                return cand
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
    if _supply_declared(model, n):
        return n
    return None


def _supply_identity(model: PowerIntentModel, scope: Optional[str],
                     name: Optional[str]) -> Optional[str]:
    """Scoped identity of a supply reference.

    A declared supply resolves to its scoped key. An undeclared one keeps its
    exact scoped form (``<scope>/<name>``) so two same-named references in
    different scopes still stay distinct instead of collapsing to one string.
    """
    if not name:
        return None
    resolved = _resolve_supply_key(model, scope, name)
    if resolved:
        return resolved
    n = name.strip().strip("/")
    if "/" in n:
        return n
    s = _scope_norm(scope)
    return f"{s}/{n}" if s else n


def _supply_equivalents(model: PowerIntentModel) -> Dict[str, List[str]]:
    """Transitive supply equivalences from ``load_upf -supply`` maps.

    Each entry relates ``(local_scope, local)`` to ``(parent_scope, parent)``;
    the closure is taken so chained maps (grandchild -> child -> top) compare
    equal. Deterministic: every list is sorted.
    """
    adj: Dict[str, set] = {}
    for entry in model.supply_maps:
        local = entry.get("local")
        parent = entry.get("parent")
        if not local or not parent:
            continue
        parent_scope = entry.get("scope") or "."
        local_scope = entry.get("local_scope") or parent_scope
        l = _supply_identity(model, local_scope, local)
        p = _supply_identity(model, parent_scope, parent)
        if not l or not p or l == p:
            continue
        adj.setdefault(l, set()).add(p)
        adj.setdefault(p, set()).add(l)
    out: Dict[str, List[str]] = {}
    for start in sorted(adj):
        seen: set = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt in sorted(adj.get(cur, ())):
                if nxt == start or nxt in seen:
                    continue
                seen.add(nxt)
                stack.append(nxt)
        out[start] = sorted(seen)
    return out


def _canonical_supply(model: PowerIntentModel, scope: Optional[str],
                      name: Optional[str],
                      equivalents: Optional[Dict[str, List[str]]] = None
                      ) -> Optional[str]:
    """Stable representative of a supply's equivalence class."""
    ident = _supply_identity(model, scope, name)
    if ident is None:
        return None
    eq = equivalents if equivalents is not None else _supply_equivalents(model)
    group = eq.get(ident)
    if not group:
        return ident
    return min([ident] + list(group))


def _match_state_supply(model: PowerIntentModel, state, pst_scope: Optional[str],
                        supply: Optional[str], supply_scope: Optional[str],
                        equivalents: Optional[Dict[str, List[str]]] = None
                        ) -> Optional[str]:
    """The key in ``state`` that denotes ``supply``, or None.

    Identity is ``(scope, name)``: a bare name in a child scope never matches a
    same-named supply in another scope unless a ``load_upf -supply`` map
    relates them. An exact raw key wins inside the same identity so flat
    behavior is unchanged.
    """
    if not supply:
        return None
    eq = equivalents if equivalents is not None else _supply_equivalents(model)
    target = _canonical_supply(model, supply_scope, supply, eq)
    if target is None:
        return None
    if supply in state.supply_states:
        if _canonical_supply(model, pst_scope, supply, eq) == target:
            return supply
    for key in state.supply_states:
        if _canonical_supply(model, pst_scope, key, eq) == target:
            return key
    return None


def _state_supply_value(model: PowerIntentModel, state, pst_scope: Optional[str],
                        supply: Optional[str], supply_scope: Optional[str],
                        equivalents: Optional[Dict[str, List[str]]] = None
                        ) -> Optional[str]:
    key = _match_state_supply(model, state, pst_scope, supply, supply_scope,
                              equivalents)
    return state.supply_states[key] if key is not None else None


def _lookup_supply_set(model: PowerIntentModel, name: Optional[str],
                       scope: Optional[str]):
    """Resolve a supply-set reference in ``scope`` (walking up), or None."""
    if not name:
        return None
    n = name.strip().strip("/")
    if "/" in n:
        return model.supply_sets.get(n)
    cur = _scope_norm(scope)
    while cur:
        found = model.supply_sets.get(f"{cur}/{n}")
        if found is not None:
            return found
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
    return model.supply_sets.get(n)


def _resolve_domain_key(model: PowerIntentModel, ref: Optional[str],
                        scope: Optional[str] = None) -> Optional[str]:
    """Resolve a strategy's bare domain reference to its scoped model key.

    The strategy's own scope is tried first; a bare-name match is accepted
    only when it is unique, so two same-named domains in sibling scopes never
    cross-resolve.
    """
    if not ref:
        return None
    if ref in model.domains:
        return ref
    s = _scope_norm(scope)
    if s:
        for prefix in _scope_spellings(s):
            cand = f"{prefix}/{ref}"
            if cand in model.domains:
                return cand
    matches = [k for k in model.domains if k.rsplit("/", 1)[-1] == ref]
    return matches[0] if len(matches) == 1 else None


def _supply_voltage_table(model: PowerIntentModel) -> Dict[str, Dict[str, float]]:
    """Map supply name -> {state_name: voltage} from declared supply states."""
    table: Dict[str, Dict[str, float]] = {}
    for st in model.supply_states:
        if st.voltage is not None:
            table.setdefault(st.parent, {})[st.name] = st.voltage
    return {k: dict(sorted(v.items())) for k, v in sorted(table.items())}


def _switch_output_aliases(model: PowerIntentModel) -> Dict[str, str]:
    """Map switch output port-paths (e.g. ``SW/vout``) to their supply net."""
    aliases: Dict[str, str] = {}
    for sw in model.switches.values():
        if not sw.output_supply:
            continue
        role = sw.output_port_role or "vout"
        aliases[f"{sw.name}/{role}"] = sw.output_supply
        aliases[f"{sw.name}/{sw.output_supply}"] = sw.output_supply
    return aliases


def _state_voltage(model: PowerIntentModel, net: Optional[str], state,
                   v_table: Dict[str, Dict[str, float]],
                   aliases: Optional[Dict[str, str]] = None,
                   pst_scope: Optional[str] = None,
                   supply_scope: Optional[str] = None,
                   equivalents: Optional[Dict[str, List[str]]] = None
                   ) -> Optional[float]:
    """Resolve the voltage of ``net`` in one PST row, if declared.

    ``net`` is a supply referenced from ``supply_scope`` (the owning domain's
    scope) while the row belongs to a PST declared in ``pst_scope``; the two
    are matched as scoped identities, following supply maps when present.
    """
    if not net:
        return None
    matched = _match_state_supply(model, state, pst_scope, net, supply_scope,
                                  equivalents)
    if matched is None and aliases:
        for alias, target in aliases.items():
            if target == net and alias in state.supply_states:
                matched = alias
                break
    if matched is None:
        return None
    val = state.supply_states[matched]
    if _value_kind(val) in ("OFF", "HIGHZ"):
        return 0.0
    for cand in (matched, matched.rsplit("/", 1)[-1], net,
                 net.rsplit("/", 1)[-1]):
        if cand in v_table and val in v_table[cand]:
            return v_table[cand][val]
    return None


def analyze_pst_voltages(model: PowerIntentModel) -> List[dict]:
    """Verify per-row voltage differences and level-shifter directionality across PSTs."""
    events: List[dict] = []
    if not model.psts or not model.domains:
        return events
    v_table = _supply_voltage_table(model)
    aliases = _switch_output_aliases(model)
    if not v_table:
        return events

    equivalents = _supply_equivalents(model)
    ls_by_domain: Dict[str, list] = {}
    for ls in model.level_shifters:
        key = _resolve_domain_key(model, ls.domain, getattr(ls, "scope", None))
        if key is not None:
            ls_by_domain.setdefault(key, []).append(ls)

    domains = sorted(model.domains.values(), key=lambda d: (d.scope, d.name))
    for pst in _ordered_psts(model):
        for state in pst.states:
            dom_volts: List[tuple] = []
            for dom in domains:
                net = _resolve_domain_power(model, dom)
                v = _state_voltage(model, net, state, v_table, aliases,
                                   pst.scope, dom.scope, equivalents)
                if v is not None and v > 0.0:
                    dom_volts.append((dom, v))
            for i in range(len(dom_volts)):
                d1, v1 = dom_volts[i]
                for j in range(i + 1, len(dom_volts)):
                    d2, v2 = dom_volts[j]
                    if d1.name == d2.name or abs(v1 - v2) < 1e-9:
                        continue
                    ls1 = ls_by_domain.get(d1.name, [])
                    ls2 = ls_by_domain.get(d2.name, [])
                    if not ls1 and not ls2:
                        events.append({
                            "type": "voltage_crossing_unshifted",
                            "pst": pst.name,
                            "state": state.name,
                            "domain_a": d1.name,
                            "voltage_a": v1,
                            "domain_b": d2.name,
                            "voltage_b": v2,
                        })
                        continue
                    for dom_owner, v_owner, v_other, strategies in (
                        (d1, v1, v2, ls1),
                        (d2, v2, v1, ls2),
                    ):
                        expected = "low_to_high" if v_owner < v_other else "high_to_low"
                        for ls in strategies:
                            if ls.rule != "both" and ls.rule != expected:
                                events.append({
                                    "type": "level_shifter_direction_mismatch",
                                    "pst": pst.name,
                                    "state": state.name,
                                    "domain": dom_owner.name,
                                    "voltage": v_owner,
                                    "other_domain": (d2.name if dom_owner is d1 else d1.name),
                                    "other_voltage": v_other,
                                    "declared_rule": ls.rule,
                                    "expected_rule": expected,
                                    "line": ls.declared_line,
                                })
    return events


def _resolve_domain_power(model: PowerIntentModel, dom) -> Optional[str]:
    """Resolve a domain's primary power to an underlying net/set name.

    A supply-set reference is resolved through its ``power`` function so
    switchability against power-switch outputs is exact. Names are resolved in
    the *domain's* scope, never the model's final cursor. Mirror of the rule
    layer's resolver, kept local to avoid an import cycle.
    """
    scope = getattr(dom, "scope", ".") or "."

    def resolve_power(val: str) -> Optional[str]:
        ss = _lookup_supply_set(model, val, scope)
        if ss is not None:
            func = ss.functions.get("power") or ss.functions.get("power_switch")
            if func:
                return func
            return val
        return val

    ps = dom.primary_supply_sets
    if "primary_power_net" in ps:
        return resolve_power(ps["primary_power_net"])
    if "primary" in ps:
        return resolve_power(ps["primary"])
    for k, v in ps.items():
        if k.lower() == "power":
            return resolve_power(v)
    return None


def _domain_supply_identity(model: PowerIntentModel, dom,
                            equivalents: Optional[Dict[str, List[str]]] = None
                            ) -> Optional[str]:
    """Canonical identity of a domain's primary power across supply maps."""
    net = _resolve_domain_power(model, dom)
    if net is None:
        return None
    return _canonical_supply(model, getattr(dom, "scope", "."), net,
                             equivalents)


def _domain_status(model: PowerIntentModel, dom, state,
                   pst_scope: Optional[str] = None,
                   equivalents: Optional[Dict[str, List[str]]] = None) -> str:
    """A domain's power status (``ON``/``OFF``/``HIGHZ``/``UNKNOWN``) in a PST row."""
    net = _resolve_domain_power(model, dom)
    if net is None:
        return "UNKNOWN"
    val = _state_supply_value(model, state, pst_scope, net,
                              getattr(dom, "scope", "."), equivalents)
    if val is None:
        return "UNKNOWN"
    return _value_kind(val)


def analyze_cross_state(model: PowerIntentModel) -> List[dict]:
    """Strict cross-state transition / tri-state analysis.

    Returns a deterministic list of events:
      * ``power_down`` -- a switchable domain is ``ON`` in the source state and
        ``OFF``/``HIGHZ`` in the destination while another domain stays ``ON``
        (an un-isolated crossing may float). ``isolated`` records whether the
        downing domain has an active isolation/clamp.
      * ``unmodeled_switch`` -- a switchable domain's power net (a power-switch
        output) never appears in any PST row, so its tri-state/floating
        behavior cannot be verified.

    A transition in which every switchable domain powers down together is a
    legal standby (no ``ON`` receiver) and is NOT flagged.
    """
    events: List[dict] = []
    if not model.psts:
        return events
    equivalents = _supply_equivalents(model)

    def _supply_id(scope, name):
        return _canonical_supply(model, scope, name, equivalents)

    switched = {_supply_id(getattr(sw, "scope", "."), sw.output_supply)
                for sw in model.switches.values() if sw.output_supply}
    switched.discard(None)
    # A PST may name a switched supply either by its net (``VDD_SW``) or by the
    # switch's output *port* path (``SW_CORE/vout``) — both are legal IEEE 1801
    # and real files use both. Comparing only against net names reported every
    # port-named supply as unmodeled, which was the whole of UPF-038 on the
    # AnyCore corpus (23 such PST columns there).
    #
    # Map every name a switch output can legitimately go by -> its net, then
    # collect the names the PSTs actually reference.
    def _output_names(sw) -> set:
        if not sw.output_supply:
            return set()
        role = sw.output_port_role or "vout"
        return {sw.output_supply,
                f"{sw.name}/{role}",
                f"{sw.name}/{sw.output_supply}"}

    referenced_raw = {supply
                      for pst in model.psts.values()
                      for state in pst.states
                      for supply in state.supply_states}
    referenced = {_supply_id(pst.scope, supply)
                  for pst in model.psts.values()
                  for state in pst.states
                  for supply in state.supply_states}
    modeled_switch_outputs = {
        _supply_id(getattr(sw, "scope", "."), sw.output_supply)
        for sw in model.switches.values()
        if sw.output_supply
        and (_supply_id(getattr(sw, "scope", "."), sw.output_supply) in referenced
             or _output_names(sw) & referenced_raw)
    }
    isolated = set()
    for iso in model.isolation:
        if not (iso.clamp_value and iso.control_signal):
            continue
        key = _resolve_domain_key(model, iso.domain,
                                  getattr(iso, "scope", None))
        if key is not None:
            isolated.add(key)
    v_table = _supply_voltage_table(model)
    aliases = _switch_output_aliases(model)

    for pst in _ordered_psts(model):
        states_by_name = {s.name: s for s in pst.states}

        # Tri-state / floating: switchable net never modeled by the PST.
        # `modeled_switch_outputs` already accounts for the port-path naming,
        # so a supply referenced as SW/vout counts as modeled here.
        if switched:
            for dom in model.domains.values():
                net = _resolve_domain_power(model, dom)
                dom_id = _supply_id(getattr(dom, "scope", "."), net)
                if dom_id and dom_id in switched \
                        and dom_id not in modeled_switch_outputs:
                    events.append({
                        "type": "unmodeled_switch",
                        "pst": pst.name,
                        "domain": dom.name,
                        "net": net,
                        # Provenance travels with the event so the rule can
                        # attribute the finding to the domain's declaration
                        # instead of leaving file/line empty.
                        "subject": dom.name,
                        "file": getattr(dom, "declared_file", None),
                        "line": getattr(dom, "declared_line", None),
                    })

            # Cross-state: un-isolated power-down into a live receiver.
            for src_name, dst_name in pst.transitions:
                src = states_by_name.get(src_name)
                dst = states_by_name.get(dst_name)
                if src is None or dst is None:
                    continue
                for dom in model.domains.values():
                    net = _resolve_domain_power(model, dom)
                    if not net:
                        continue
                    dom_id = _supply_id(getattr(dom, "scope", "."), net)
                    if dom_id not in switched:
                        continue
                    from_kind = _domain_status(model, dom, src, pst.scope,
                                               equivalents)
                    to_kind = _domain_status(model, dom, dst, pst.scope,
                                             equivalents)
                    if from_kind != "ON" or to_kind not in ("OFF", "HIGHZ"):
                        continue
                    receivers = [
                        d.name for d in model.domains.values()
                        if d.name != dom.name
                        and _domain_status(model, d, dst, pst.scope,
                                           equivalents) == "ON"
                    ]
                    if not receivers:
                        continue
                    events.append({
                        "type": "power_down",
                        "pst": pst.name,
                        "src": src_name,
                        "dst": dst_name,
                        "domain": dom.name,
                        "from": from_kind,
                        "to": to_kind,
                        "receivers": receivers,
                        "isolated": dom.name in isolated,
                    })

        # DVFS / multi-rail voltage scaling transitions between live states.
        for src_name, dst_name in pst.transitions:
            src = states_by_name.get(src_name)
            dst = states_by_name.get(dst_name)
            if src is None or dst is None:
                continue
            for dom in model.domains.values():
                net = _resolve_domain_power(model, dom)
                v_from = _state_voltage(model, net, src, v_table, aliases,
                                        pst.scope, getattr(dom, "scope", "."),
                                        equivalents)
                v_to = _state_voltage(model, net, dst, v_table, aliases,
                                      pst.scope, getattr(dom, "scope", "."),
                                      equivalents)
                if (v_from is not None and v_to is not None
                        and v_from > 0.0 and v_to > 0.0
                        and abs(v_from - v_to) >= 1e-9):
                    events.append({
                        "type": "voltage_transition",
                        "pst": pst.name,
                        "src": src_name,
                        "dst": dst_name,
                        "domain": dom.name,
                        "net": net,
                        "from_voltage": v_from,
                        "to_voltage": v_to,
                    })
    return events


def analyze_pst_composition(model: PowerIntentModel) -> List[dict]:
    """Cross-check child PST rows against the parent table they map into.

    A ``load_upf -supply`` map relates a child-scope supply to a parent-scope
    supply. A child row that powers the local supply ``ON`` while the mapped
    parent supply is ``OFF``/``HIGHZ`` is an inconsistent composition: the
    child claims power its source does not provide. When both tables name the
    same state the comparison is direct; otherwise the child ``ON`` row is
    inconsistent only when the parent supply is modeled and never ``ON``.

    Deterministic; flat designs (no supply maps) and single-table designs
    yield no events, so their behavior is unchanged.
    """
    events: List[dict] = []
    if len(model.psts) < 2 or not model.supply_maps:
        return events
    equivalents = _supply_equivalents(model)
    psts = _ordered_psts(model)
    seen: set = set()

    def _append(entry, cpst, cstate, cval, ppst, pstate, pval):
        key = (cpst.name, cstate.name, entry.get("local_scope"),
               entry.get("local"), ppst.name,
               pstate.name if pstate is not None else None)
        if key in seen:
            return
        seen.add(key)
        events.append({
            "type": "supply_state_inconsistent",
            "pst": cpst.name,
            "state": cstate.name,
            "scope": cpst.scope,
            "supply": entry.get("local"),
            "value": cval,
            "mapped_parent": entry.get("parent"),
            "parent_scope": ppst.scope,
            "parent_pst": ppst.name,
            "parent_state": pstate.name if pstate is not None else None,
            "parent_value": pval,
            "file": entry.get("file"),
            "line": cstate.declared_line or entry.get("line"),
        })

    for entry in sorted(model.supply_maps, key=lambda m: (
            _scope_norm(m.get("scope")), _scope_norm(m.get("local_scope")),
            m.get("local") or "", m.get("parent") or "", m.get("line") or 0)):
        local = entry.get("local")
        parent = entry.get("parent")
        if not local or not parent:
            continue
        parent_scope = _scope_norm(entry.get("scope"))
        local_scope = _scope_norm(entry.get("local_scope") or entry.get("scope"))
        child_psts = [p for p in psts if _scope_norm(p.scope) == local_scope]
        parent_psts = [p for p in psts if _scope_norm(p.scope) == parent_scope]
        if not child_psts or not parent_psts:
            continue
        for cpst in child_psts:
            for cstate in cpst.states:
                cval = _state_supply_value(model, cstate, cpst.scope, local,
                                           local_scope, equivalents)
                if cval is None or _value_kind(cval) != "ON":
                    continue
                for ppst in parent_psts:
                    same = [ps for ps in ppst.states if ps.name == cstate.name]
                    if same:
                        for pstate in same:
                            pval = _state_supply_value(
                                model, pstate, ppst.scope, parent,
                                parent_scope, equivalents)
                            if pval is not None and \
                                    _value_kind(pval) in ("OFF", "HIGHZ"):
                                _append(entry, cpst, cstate, cval, ppst,
                                        pstate, pval)
                        continue
                    parent_vals = [
                        (ps, _state_supply_value(model, ps, ppst.scope, parent,
                                                parent_scope, equivalents))
                        for ps in ppst.states
                    ]
                    parent_vals = [(ps, v) for ps, v in parent_vals
                                   if v is not None]
                    if parent_vals and not any(
                            _value_kind(v) == "ON" for _, v in parent_vals):
                        ps, pval = parent_vals[0]
                        _append(entry, cpst, cstate, cval, ppst, None,
                                f"{pval} (never ON in {ppst.name})")
    return events


__all__ = [
    "PstAnalysis",
    "analyze_pst",
    "analyze_cross_state",
    "analyze_pst_composition",
    "analyze_pst_voltages",
    "_value_kind",
]