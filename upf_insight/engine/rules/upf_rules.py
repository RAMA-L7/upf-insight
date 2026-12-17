"""UPF rule implementations - deterministic handlers keyed by rule code.

Each handler takes a PowerIntentModel and returns a list of Finding. Handlers
are registered in RULE_HANDLERS; the checker dispatches registered rules to
them. Mirror of sdc-tools rule style: pure, evidence-first, no side effects.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional

from ...model.power_model import PowerIntentModel, resolve_scoped_key
from .finding import Finding
from ..pst.analyzer import (
    analyze_cross_state,
    analyze_pst_composition,
    analyze_pst_voltages,
    _lookup_supply_set,
    _resolve_supply_key,
    _value_kind,
)

#: handler signature: (model) -> list[Finding]
RuleHandler = Callable[[PowerIntentModel], List[Finding]]

RULE_HANDLERS: Dict[str, RuleHandler] = {}


def _register(code: str):
    def deco(fn: RuleHandler) -> RuleHandler:
        RULE_HANDLERS[code] = fn
        return fn

    return deco


def _ordered_psts(model: PowerIntentModel) -> list:
    """PSTs in a deterministic order: scope, name, declaration line.

    Same-named tables in different scopes are distinct objects; sorting by
    scope first keeps finding order independent of load order.
    """
    return sorted(model.psts.values(),
                  key=lambda p: (getattr(p, "scope", ".") or ".", p.name,
                                 p.declared_line or 0))


def _supply_lookup(model: PowerIntentModel, name: str,
                   scope: Optional[str] = None):
    """Resolve a supply name to (net|set|port, scope) if it exists.

    ``scope`` is the scope the reference appears in (a strategy's declared
    scope); the name is resolved as ``<scope>/<name>`` first so child-scoped
    supplies like ``core_a/vdd_core_sw`` resolve to their own scope even
    when the model's current scope points elsewhere at rule time. Resolution
    uses the shared scope-aware lookup, so ``/a/VDD`` and ``a/VDD`` are the
    same object. Falls back to the model's current scope, then to a bare-name
    match."""
    for sc in (scope, model.current_scope):
        if not sc or sc in (".", ""):
            continue
        for kind, table in (("net", model.supply_nets),
                            ("set", model.supply_sets),
                            ("port", model.supply_ports)):
            key = resolve_scoped_key(table, name, sc)
            if key is not None:
                return kind, key
    for kind, table in (("net", model.supply_nets),
                        ("set", model.supply_sets),
                        ("port", model.supply_ports)):
        key = resolve_scoped_key(table, name, model.current_scope)
        if key is not None:
            return kind, key
        if name in table:
            return kind, name
    return None, None


# ---------------------------------------------------------------------------
# Layer 1 - Syntax
# ---------------------------------------------------------------------------

@_register("UPF-001")
def _unknown_command(model: PowerIntentModel):
    return [
        Finding(rule="UPF-001", severity="error",
                message=f"Unknown UPF command: '{cmd}'",
                support="UNSUPPORTED")
        for cmd in model.unsupported_commands
    ]


@_register("UPF-002")
def _illegal_option(model: PowerIntentModel):
    return [
        Finding(rule="UPF-002", severity="error",
                message=s["message"], line=s["line"], support=s.get("support"))
        for s in model.syntax_issues if s["rule"] == "UPF-002"
    ]


@_register("UPF-003")
def _missing_required_argument(model: PowerIntentModel):
    return [
        Finding(rule="UPF-003", severity="error",
                message=s["message"], line=s["line"], support=s.get("support"))
        for s in model.syntax_issues if s["rule"] == "UPF-003"
    ]


@_register("UPF-004")
def _unsupported_version(model: PowerIntentModel):
    return [
        Finding(rule="UPF-004", severity="warning",
                message=s["message"], line=s["line"], support=s.get("support"))
        for s in model.syntax_issues if s["rule"] == "UPF-004"
    ]


@_register("UPF-005")
def _deprecated_syntax(model: PowerIntentModel):
    return [
        Finding(rule="UPF-005", severity="warning",
                message=s["message"], line=s["line"], support=s.get("support"))
        for s in model.syntax_issues if s["rule"] == "UPF-005"
    ]


@_register("UPF-006")
def _malformed_tcl(model: PowerIntentModel):
    return [
        Finding(rule="UPF-006", severity="error",
                message=s["message"], line=s["line"], support=s.get("support"))
        for s in model.syntax_issues if s["rule"] == "UPF-006"
    ]


# ---------------------------------------------------------------------------
# Layer 3 - Supply & domain integrity
# ---------------------------------------------------------------------------

@_register("UPF-020")
def _domain_missing_primary(model: PowerIntentModel):
    findings = []
    for key, dom in model.domains.items():
        if not dom.primary_supply_sets:
            findings.append(Finding(
                rule="UPF-020", severity="error",
                message=f"Power domain '{dom.name}' has no primary supply "
                        f"(-primary_supply_set / set_domain_supply_net).",
                line=dom.declared_line))
    return findings


def _driven_supply_names(model: PowerIntentModel) -> set:
    """Supply names that something in the power intent actively drives.

    ``connect_supply_net`` targets are recorded on the net itself; the other
    driver is a power switch output (the switch produces that rail). Judging
    "unconnected" from connect_supply_net alone reported every switched
    domain rail in AnyCore as orphaned even though each was a switch output.

    Being *consumed* - a switch input, a domain's primary power/ground, a
    supply-set function, an isolation/retention supply, a PST column - is not
    a driver: a rail that only ever appears on the receiving side is exactly
    the dangling supply this rule exists to report.
    """
    names: set = set()
    for sw in model.switches.values():
        if sw.output_supply:
            names.add(sw.output_supply)
    return names


@_register("UPF-022")
def _unconnected_supplies(model: PowerIntentModel):
    driven = _driven_supply_names(model)
    findings = []
    for key, net in model.supply_nets.items():
        if net.connected_to or net.name in driven or key in driven:
            continue
        findings.append(Finding(
            rule="UPF-022", severity="warning",
            message=f"Supply net '{net.name}' has no driver in this file "
                    f"(not connected to any supply port/net/set and not a "
                    f"power-switch output) - if another UPF file drives it, "
                    f"validate the files as a load set.",
            line=net.declared_line, subject=net.name))
    return findings


@_register("UPF-023")
def _supply_set_missing_functions(model: PowerIntentModel):
    findings = []
    for key, ss in model.supply_sets.items():
        if "power" not in ss.functions and "ground" not in ss.functions:
            findings.append(Finding(
                rule="UPF-023", severity="error",
                message=f"Supply set '{ss.name}' has no power or ground function.",
                line=ss.declared_line))
    return findings


@_register("UPF-021")
def _domain_element_overlap(model: PowerIntentModel):
    """An instance may belong to only one power domain."""
    findings = []
    owner: dict = {}
    for key, dom in model.domains.items():
        for elem in dom.elements:
            prev = owner.get(elem)
            if prev is not None and prev != dom.name:
                findings.append(Finding(
                    rule="UPF-021", severity="error",
                    message=f"Instance '{elem}' belongs to both power domains "
                            f"'{prev}' and '{dom.name}'.",
                    line=dom.declared_line))
            owner.setdefault(elem, dom.name)
    return findings


@_register("UPF-024")
def _supply_connectivity_mismatch(model: PowerIntentModel):
    """A supply net connected to an unknown/undeclared target.

    A target is known when it names a declared port/net/set. Two spellings
    are accepted for the same object: the historical bare-name form (``VDD``)
    and the scoped path hierarchical files actually write
    (``exePipe3/VDD``), resolved through the shared scope-aware lookup so a
    declaration stored as ``/exePipe3/VDD`` and a reference written
    ``exePipe3/VDD`` are the same supply.
    """
    findings = []
    known_ports = {p.name for p in model.supply_ports.values()}
    known_nets = {n.name for n in model.supply_nets.values()}
    tables = (model.supply_nets, model.supply_ports, model.supply_sets)
    for key, net in model.supply_nets.items():
        for target in net.connected_to:
            # target may be a bare name, a set name, or a {net ...} group.
            t = target.strip("{}")
            if t.startswith("net "):
                t = t.split()[1]
            if t in known_ports or t in known_nets or \
                    t in model.supply_sets:
                continue
            if any(resolve_scoped_key(table, t, net.scope) is not None
                   for table in tables):
                continue
            findings.append(Finding(
                rule="UPF-024", severity="warning",
                message=f"Supply net '{net.name}' is connected to unknown "
                        f"target '{target}' (not a declared port/net/set).",
                line=net.declared_line))
    return findings


@_register("UPF-025")
def _unused_supply_state(model: PowerIntentModel):
    """A supply state/voltage is declared but never referenced.

    States on a power-switch output are derived from the switch's own on/off
    conditions: whether the PST models that column is UPF-038's question, and
    reporting each derived state as "unused" only repeats it (in AnyCore every
    switch-output state fired while the real gap was the missing PST). One
    finding per parent supply, naming every unreferenced state on it.
    """
    used_parents: set = set()
    for pst in _ordered_psts(model):
        for state in pst.states:
            used_parents.update(state.supply_states.keys())
    for ss in model.supply_sets.values():
        for func in ss.functions.values():
            used_parents.add(func.strip("{}"))
    switch_ports: set = set()
    for sw in model.switches.values():
        if sw.output_supply:
            switch_ports.add(sw.output_supply)
            switch_ports.add(f"{sw.name}/{sw.output_port_role or 'vout'}")
    unused: Dict[str, list] = {}
    for st in model.supply_states:
        if st.parent in used_parents or st.parent in switch_ports:
            continue
        unused.setdefault(st.parent, []).append(st)
    findings = []
    for parent, states in unused.items():
        names = sorted({s.name for s in states})
        findings.append(Finding(
            rule="UPF-025", severity="info",
            message=f"Supply state{'s' if len(names) > 1 else ''} "
                    f"{', '.join(repr(n) for n in names)} on '{parent}' "
                    f"{'are' if len(names) > 1 else 'is'} never referenced by "
                    f"a PST or supply-set function.",
            line=states[0].declared_line, subject=parent))
    return findings


# ---------------------------------------------------------------------------
# Layer 4 - PST
# ---------------------------------------------------------------------------

def _declared_supply_states(model: PowerIntentModel) -> Dict[str, set]:
    """Map supply name -> set of declared state names (from add_port_state /
    add_supply_state)."""
    per_supply: Dict[str, set] = {}
    for st in model.supply_states:
        per_supply.setdefault(st.parent, set()).add(st.name)
    return per_supply


def _pst_state_combinations(pst) -> List[set]:
    """Each PST row's (supply, state) pairs as a set for overlap checks."""
    return [
        frozenset((s, v) for s, v in state.supply_states.items())
        for state in pst.states
    ]


@_register("UPF-030")
def _declared_state_never_used(model: PowerIntentModel):
    """A declared supply state never used by the PST is a coverage gap."""
    findings = []
    if not model.psts:
        return findings
    used: set = set()
    for pst in _ordered_psts(model):
        for state in pst.states:
            used.update((s, v) for s, v in state.supply_states.items())
    for st in model.supply_states:
        if (st.parent, st.name) not in used:
            findings.append(Finding(
                rule="UPF-030", severity="warning",
                message=f"Supply state '{st.name}' on supply '{st.parent}' is "
                        f"declared but never used by the PST.",
                line=st.declared_line))
    return findings


@_register("UPF-031")
def _pst_uses_undeclared_state(model: PowerIntentModel):
    """A PST row uses a supply state that was never declared."""
    findings = []
    declared = _declared_supply_states(model)
    for pst in _ordered_psts(model):
        for state in pst.states:
            for supply, value in state.supply_states.items():
                if value not in declared.get(supply, set()):
                    findings.append(Finding(
                        rule="UPF-031", severity="error",
                        message=f"PST '{pst.name}' state '{state.name}' uses "
                                f"undeclared state '{value}' on supply "
                                f"'{supply}'.",
                        line=state.declared_line))
    return findings


@_register("UPF-032")
def _missing_pst(model: PowerIntentModel):
    if model.supply_states and not model.psts:
        return [Finding(
            rule="UPF-032", severity="warning",
            message="Power states are declared but no create_pst was issued.",
            support="PARTIAL")]
    return []


@_register("UPF-033")
def _empty_or_unreachable_pst_state(model: PowerIntentModel):
    """A PST state covering no legal combination, or unreachable from the
    initial state given the declared transitions."""
    findings = []
    for pst in _ordered_psts(model):
        if not pst.states:
            continue
        for state in pst.states:
            if not state.supply_states:
                findings.append(Finding(
                    rule="UPF-033", severity="warning",
                    message=f"PST '{pst.name}' state '{state.name}' has no "
                            f"supply bindings - covers no legal power "
                            f"combination.",
                    line=state.declared_line))
        # Reachability: a state with no incoming transition and no self-loop
        # is unreachable unless it is the initial state.
        if pst.transitions and len(pst.states) > 1:
            initial = pst.states[0].name
            incoming: set = set()
            for src, dst in pst.transitions:
                incoming.add(dst)
            for state in pst.states:
                if state.name == initial:
                    continue
                if state.name not in incoming and \
                        (state.name, state.name) not in pst.transitions:
                    findings.append(Finding(
                        rule="UPF-033", severity="warning",
                        message=f"PST '{pst.name}' state '{state.name}' is "
                                f"unreachable - no transition targets it.",
                        line=state.declared_line))
    return findings


@_register("UPF-034")
def _duplicate_pst_states(model: PowerIntentModel):
    """Duplicate state names or identical supply-state combinations."""
    findings = []
    for pst in _ordered_psts(model):
        names = [s.name for s in pst.states]
        seen: set = set()
        for name in names:
            if name in seen:
                findings.append(Finding(
                    rule="UPF-034", severity="warning",
                    message=f"PST '{pst.name}' declares duplicate state '{name}'.",
                    line=pst.declared_line))
            seen.add(name)
        combos: set = set()
        for state in pst.states:
            combo = frozenset((s, v) for s, v in state.supply_states.items())
            if combo in combos and combo:
                findings.append(Finding(
                    rule="UPF-034", severity="warning",
                    message=f"PST '{pst.name}' states '{state.name}' duplicate "
                            f"an existing supply-state combination.",
                    line=state.declared_line))
            combos.add(combo)
    return findings


@_register("UPF-035")
def _undeclared_transition(model: PowerIntentModel):
    """add_state_transition names a state that is not a PST row."""
    findings = []
    for pst in _ordered_psts(model):
        names = {s.name for s in pst.states}
        for src, dst in pst.transitions:
            if src not in names or dst not in names:
                bad = [n for n in (src, dst) if n not in names]
                findings.append(Finding(
                    rule="UPF-035", severity="warning",
                    message=f"PST '{pst.name}' transition '{src}' -> '{dst}' "
                            f"references undeclared state(s): "
                            f"{', '.join(bad)}.",
                    line=pst.declared_line))
    return findings


@_register("UPF-036")
def _strategy_not_pst_conditioned(model: PowerIntentModel):
    """Isolation/level-shifter strategies must be conditioned on the PST.

    Statically we can only confirm the *opportunity* exists: when a strategy is
    present, the design should own a PST to condition it. Without the full
    supply-state/strategy conditioning graph this is PARTIAL.
    """
    findings = []
    strategies = list(model.isolation) + list(model.level_shifters)
    if not strategies:
        return findings
    if not model.psts:
        findings.append(Finding(
            rule="UPF-036", severity="warning",
            message=f"{len(strategies)} isolation/level-shifter strategy(ies) "
                    f"present but no PST exists to condition them on.",
            support="PARTIAL"))
    return findings


@_register("UPF-037")
def _unsolated_power_down_crossing(model: PowerIntentModel):
    """Cross-state: a switchable domain powers down while a receiver stays on.

    Emitted only for declared PST transitions where the downing domain is
    ``ON`` in the source state and ``OFF``/``HIGHZ`` in the destination while
    another domain remains ``ON``, and the downing domain has no active
    isolation/clamp. Connectivity is netlist-dependent, hence NETLIST_REQUIRED.
    """
    findings = []
    for ev in analyze_cross_state(model):
        if ev["type"] != "power_down" or ev["isolated"]:
            continue
        recv = ", ".join(ev["receivers"])
        findings.append(Finding(
            rule="UPF-037", severity="warning",
            message=(
                f"Cross-state transition '{ev['pst']}' {ev['src']}->{ev['dst']} "
                f"powers domain '{ev['domain']}' {ev['to']} while '{recv}' "
                f"remains powered; domain '{ev['domain']}' has no active "
                f"isolation/clamp and its outputs may float into '{recv}'."
            ),
            support="NETLIST_REQUIRED"))
    return findings


@_register("UPF-038")
def _switchable_net_not_modeled(model: PowerIntentModel):
    """Tri-state/floating: a switchable domain's power net is absent from the PST."""
    findings = []
    # switch name -> the switch producing `net`, so the finding can cite the
    # relationship it checked rather than only its conclusion.
    producer = {sw.output_supply: sw for sw in model.switches.values()
                if sw.output_supply}
    referenced = {supply
                  for pst in model.psts.values()
                  for state in pst.states
                  for supply in state.supply_states}
    for ev in analyze_cross_state(model):
        if ev["type"] != "unmodeled_switch":
            continue
        net = ev["net"]
        sw = producer.get(net)
        evidence = [f"Domain: {ev['domain']}",
                    f"Primary supply: {net}"]
        if sw is not None:
            role = sw.output_port_role or "vout"
            evidence += [
                f"Power switch: {sw.name}",
                f"Input supply: {sw.input_supply}",
                f"Output supply: {net} (as {sw.name}/{role})",
            ]
        evidence.append(f"PST checked: {ev.get('pst', '(none)')}")
        evidence.append("PST supplies referencing it: none")
        findings.append(Finding(
            rule="UPF-038", severity="warning",
            message=(
                f"Switchable domain '{ev['domain']}' primary supply "
                f"'{net}' (a power-switch output) is never modeled by any "
                f"PST state; its tri-state/floating power behavior cannot be "
                f"verified."
            ),
            line=ev.get("line"),
            file=ev.get("file") or "",
            subject=ev.get("subject") or ev["domain"],
            evidence=evidence,
            support="NETLIST_REQUIRED"))
    return findings


# ---------------------------------------------------------------------------
# Layer 5 - Strategies
# ---------------------------------------------------------------------------

def _switchable_outputs(model: PowerIntentModel) -> set:
    """Nets produced by a power switch (i.e. switchable / not always-on)."""
    return {sw.output_supply for sw in model.switches.values() if sw.output_supply}


def _switch_supply_names(model: PowerIntentModel) -> set:
    """Every name a power-switch supply port can legitimately be referenced by.

    ``create_power_switch SW -output_supply_port {vout VDD_SW}`` defines the
    port ``SW/vout``; IEEE 1801 lets later commands (``add_port_state``, PST
    columns) reference that port path instead of the underlying net. The model
    records the ports on the switch object rather than in the supply definition
    table, so reference-integrity checks must consult the switch table or they
    report a defined port as undefined - the documented AnyCore UPF-010 gap.
    """
    names: set = set()
    for key, sw in model.switches.items():
        for role, net in ((sw.output_port_role or "vout", sw.output_supply),
                          (sw.input_port_role or "vin", sw.input_supply)):
            if not net:
                continue
            names.add(f"{sw.name}/{role}")
            names.add(f"{sw.name}/{net}")
            names.add(f"{key}/{role}")
            names.add(f"{key}/{net}")
    return names


def _domain_primary_power(model: PowerIntentModel, dom) -> Optional[str]:
    """Return the power net/set a domain relies on, or None if unknnown.

    A supply-set reference is resolved through its `power` function to the
    underlying net, so switchability against power-switch outputs is exact.
    Resolution happens in the *domain's* scope (walking up), never the
    model's final cursor.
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

    if "primary_power_net" in dom.primary_supply_sets:
        return resolve_power(dom.primary_supply_sets["primary_power_net"])
    if "primary" in dom.primary_supply_sets:
        return resolve_power(dom.primary_supply_sets["primary"])
    for key, val in dom.primary_supply_sets.items():
        if key.lower() == "power":
            return resolve_power(val)
    return None


def _domain_by_name(model: PowerIntentModel, name: str, scope: str | None = None):
    """Resolve a bare domain name declared in ``scope``.

    Strategies store the bare ``-domain`` string but are themselves built in a
    known scope, so resolution must use that scope rather than the model's
    final cursor — otherwise the same input yields different findings
    depending on the order the files were listed.
    """
    if not name:
        return None
    key = model.scope_key(name, scope if scope is not None else model.current_scope)
    return model.domains.get(key) or model.domains.get(name)


@_register("UPF-039")
def _impossible_pst_state(model: PowerIntentModel):
    """A PST row where a switch output is ON while its input is OFF.

    A power switch cannot produce power from a dead input. If a PST state
    declares the switch output ON but the input supply OFF, the state is
    physically impossible - it models power appearing out of nowhere.
    """
    findings = []
    for pst in _ordered_psts(model):
        for state in pst.states:
            for sw in model.switches.values():
                if not (sw.input_supply and sw.output_supply):
                    continue
                inp = state.supply_states.get(sw.input_supply)
                out = state.supply_states.get(sw.output_supply)
                if inp and out and _value_kind(out) == "ON" and _value_kind(inp) == "OFF":
                    findings.append(Finding(
                        rule="UPF-039", severity="error",
                        message=f"PST '{pst.name}' state '{state.name}' declares "
                                f"switch output '{sw.output_supply}' ON while "
                                f"its input supply '{sw.input_supply}' is OFF - "
                                f"physically impossible power state.",
                        line=state.declared_line))
    return findings


def _pst_values_by_supply(model: PowerIntentModel) -> Dict[str, set]:
    """Every value a supply takes across the legal PST rows."""
    values: Dict[str, set] = {}
    for pst in _ordered_psts(model):
        for state in pst.states:
            for supply, value in state.supply_states.items():
                values.setdefault(supply, set()).add(value)
    return values


@_register("UPF-040")
def _isolation_non_always_on(model: PowerIntentModel):
    """Isolation supply must be always-on.

    Static: a supply that is a power-switch output can power down, so it cannot
    back an isolation strategy (error). Otherwise the PST decides what it can:
    a supply that never takes an OFF state in any legal PST row is always-on
    within the modeled power states (no finding), a supply the PST shows OFF is
    reported with the offending value, and a supply the PST does not model
    stays a PARTIAL advisory - aggregated per supply so N strategies sharing
    one rail are one finding, not N.
    """
    findings = []
    switched = _switchable_outputs(model)
    pst_values = _pst_values_by_supply(model)
    pending: Dict[str, list] = {}
    for iso in model.isolation:
        if not iso.isolation_supply:
            continue
        kind, key = _supply_lookup(model, iso.isolation_supply,
                                   getattr(iso, "scope", None))
        if kind is None:
            findings.append(Finding(
                rule="UPF-040", severity="error",
                message=f"Isolation for domain '{iso.domain}' uses unknown "
                        f"isolation supply '{iso.isolation_supply}' - cannot be "
                        f"guaranteed always-on.",
                line=iso.declared_line, subject=iso.domain))
            continue
        # Resolve a supply set through its power function to the net, so
        # switchability (vs power-switch outputs) is exact.
        target = iso.isolation_supply
        if kind == "set":
            ss = model.supply_sets.get(key)
            if ss is not None:
                target = ss.functions.get("power") or target
        if target in switched:
            findings.append(Finding(
                rule="UPF-040", severity="error",
                message=f"Isolation supply '{iso.isolation_supply}' is a "
                        f"power-switch output (can power down); it must be "
                        f"always-on.",
                line=iso.declared_line, subject=iso.domain))
            continue
        values = (pst_values.get(iso.isolation_supply)
                  or pst_values.get(target) or set())
        kinds = {_value_kind(v) for v in values}
        if values and "OFF" not in kinds:
            # Every legal PST row keeps this supply powered: always-on is
            # proven within the modeled state space, nothing to review.
            continue
        if "OFF" in kinds:
            off_values = sorted(v for v in values if _value_kind(v) == "OFF")
            findings.append(Finding(
                rule="UPF-040", severity="warning",
                message=f"Isolation supply '{iso.isolation_supply}' can power "
                        f"down: the PST uses state(s) "
                        f"{', '.join(off_values)} for it; confirm isolation is "
                        f"not relied on in those states.",
                line=iso.declared_line, support="PARTIAL",
                subject=iso.domain))
            continue
        pending.setdefault(iso.isolation_supply, []).append(iso)
    for supply, strategies in pending.items():
        domains = sorted({s.domain for s in strategies})
        findings.append(Finding(
            rule="UPF-040", severity="warning",
            message=f"Isolation supply '{supply}' always-on status must be "
                    f"confirmed against the PST / supply states: no PST row "
                    f"references it for {len(strategies)} isolation "
                    f"strateg{'y' if len(strategies) == 1 else 'ies'} "
                    f"(domains: {', '.join(domains[:8])}"
                    f"{', ...' if len(domains) > 8 else ''}).",
            line=strategies[0].declared_line, support="PARTIAL",
            subject=domains[0] if len(domains) == 1 else "",
            evidence=[f"Isolation domain: {d}" for d in domains]))
    return findings


@_register("UPF-041")
def _isolation_self_in_switchable(model: PowerIntentModel):
    """Isolation located `self` inside a switchable domain loses its supply."""
    findings = []
    switched = _switchable_outputs(model)
    for iso in model.isolation:
        # Placement is governed by set_isolation_control -location when the
        # file gives one; set_isolation's -location is the legacy spelling and
        # defaults to 'self'. Reading only iso.location flagged every AnyCore
        # isolation whose control explicitly places the cells in the parent.
        location = iso.control_location or iso.location
        if location != "self":
            continue
        dom = _domain_by_name(model, iso.domain, iso.scope)
        if dom is None:
            continue
        primary = _domain_primary_power(model, dom)
        if primary and primary in switched:
            findings.append(Finding(
                rule="UPF-041", severity="error",
                message=f"Isolation for domain '{iso.domain}' is located 'self' "
                        f"but the domain's primary supply '{primary}' is "
                        f"switchable - isolation cells would lose power.",
                line=iso.declared_line, subject=iso.domain))
    return findings


@_register("UPF-042")
def _missing_isolation_crossing(model: PowerIntentModel):
    """Crossings out of a switchable domain need isolation.

    Without a netlist the crossing set is unknown; flag the risk only when a
    switchable domain has no isolation strategy at all.
    """
    findings = []
    switched = _switchable_outputs(model)
    isolated = {iso.domain for iso in model.isolation}
    for key, dom in model.domains.items():
        primary = _domain_primary_power(model, dom)
        if not primary or primary not in switched:
            continue
        if dom.name not in isolated:
            findings.append(Finding(
                rule="UPF-042", severity="warning",
                message=f"Switchable domain '{dom.name}' has no isolation "
                        f"strategy - crossings may leak; confirm against the "
                        f"netlist.",
                line=dom.declared_line, support="NETLIST_REQUIRED",
                subject=dom.name))
    return findings


@_register("UPF-043")
def _redundant_isolation(model: PowerIntentModel):
    """Isolation on an always-on (non-switchable) domain is redundant."""
    findings = []
    switched = _switchable_outputs(model)
    for iso in model.isolation:
        dom = _domain_by_name(model, iso.domain, iso.scope)
        if dom is None:
            continue
        primary = _domain_primary_power(model, dom)
        if primary and primary not in switched:
            findings.append(Finding(
                rule="UPF-043", severity="info",
                message=f"Isolation on domain '{iso.domain}' is redundant - "
                        f"primary supply '{primary}' is not switchable.",
                line=iso.declared_line, subject=iso.domain))
    return findings


@_register("UPF-044")
def _isolation_missing_inout(model: PowerIntentModel):
    """applies_to without inouts may leak bidirectional crossings.

    Without a netlist the inout crossing set is unknown, so this stays a
    NETLIST_REQUIRED advisory. Strategies that share one -applies_to value in
    a file are one finding listing the affected domains: the fact is "this
    applies_to does not cover inouts", not one fact per strategy.
    """
    grouped: Dict[tuple, list] = {}
    for iso in model.isolation:
        # -applies_to takes a brace list ({outputs inouts}); the model keeps
        # the raw option text, so strip braces before tokenizing or 'inouts}'
        # never matches and a covered inout is reported as uncovered.
        tokens = {t for t in iso.applies_to.strip("{}").replace(",", " ").split()}
        if "inout" in tokens or "inouts" in tokens:
            continue
        grouped.setdefault((iso.declared_file or "", iso.applies_to),
                           []).append(iso)
    findings = []
    for (_, applies_to), strategies in grouped.items():
        domains = sorted({s.domain for s in strategies})
        findings.append(Finding(
            rule="UPF-044", severity="warning",
            message=f"{len(strategies)} isolation "
                    f"strateg{'y' if len(strategies) == 1 else 'ies'} use "
                    f"-applies_to '{applies_to}' and do not cover inouts; "
                    f"bidirectional crossings may leak (domains: "
                    f"{', '.join(domains[:8])}"
                    f"{', ...' if len(domains) > 8 else ''}).",
            line=strategies[0].declared_line, support="NETLIST_REQUIRED",
            subject=domains[0] if len(domains) == 1 else "",
            evidence=[f"Isolation domain: {d}" for d in domains]))
    return findings


@_register("UPF-045")
def _isolation_without_control(model: PowerIntentModel):
    findings = []
    for iso in model.isolation:
        if not iso.control_signal:
            findings.append(Finding(
                rule="UPF-045", severity="error",
                message=f"Isolation for domain '{iso.domain}' has no "
                        f"set_isolation_control (missing -isolation_signal).",
                line=iso.declared_line, subject=iso.domain))
    return findings


@_register("UPF-046")
def _invalid_clamp_value(model: PowerIntentModel):
    """Clamp must be 0/1 or a declared supply state; and must not be absent.

    A clamp value is what holds the isolated output at a defined level. Without
    one the output floats while isolation is active, so the absence is flagged
    as a warning (distinct from an outright invalid value, which is an error).
    """
    findings = []
    known = {s.name for s in model.supply_states}
    for iso in model.isolation:
        if not iso.clamp_value:
            findings.append(Finding(
                rule="UPF-046", severity="warning",
                message=f"Isolation for domain '{iso.domain}' has no "
                        f"-clamp_value; its outputs are undefined (floating) "
                        f"while isolation is active.",
                line=iso.declared_line, subject=iso.domain))
            continue
        val = iso.clamp_value.strip()
        if val in ("0", "1"):
            continue
        if val in known:
            continue
        findings.append(Finding(
            rule="UPF-046", severity="error",
            message=f"Isolation for domain '{iso.domain}' uses clamp value "
                    f"'{iso.clamp_value}' - must be 0, 1, or a declared supply "
                    f"state.",
            line=iso.declared_line, subject=iso.domain))
    return findings


def _always_on_ports(model: PowerIntentModel) -> set:
    """Ports carrying an explicit ``always_on true`` UPF attribute."""
    return {
        name for name, attrs in model.port_attributes.items()
        if any("always_on" in a.lower() and "true" in a.lower() for a in attrs)
    }


@_register("UPF-047")
def _isolation_control_not_always_on(model: PowerIntentModel):
    """The isolation enable must itself be always-on.

    If the control signal carries an explicit `always_on true` attribute it is
    VALIDATED; otherwise the driver's domain is unknown without a netlist, so
    this stays a PARTIAL advisory, aggregated per file - one finding listing
    every unproven control instead of one finding per strategy.
    """
    always_on = _always_on_ports(model)
    grouped: Dict[str, list] = {}
    for iso in model.isolation:
        if not iso.control_signal or iso.control_signal in always_on:
            continue
        grouped.setdefault(iso.declared_file or "", []).append(iso)
    findings = []
    for strategies in grouped.values():
        signals = sorted({s.control_signal for s in strategies})
        domains = sorted({s.domain for s in strategies})
        target = (f"domain '{domains[0]}'" if len(domains) == 1
                  else f"{len(domains)} domains")
        findings.append(Finding(
            rule="UPF-047", severity="warning",
            message=f"Isolation control{'s' if len(signals) > 1 else ''} "
                    f"{', '.join(repr(s) for s in signals[:6])}"
                    f"{', ...' if len(signals) > 6 else ''} for {target} must "
                    f"be always-on; confirm none are powered down.",
            line=strategies[0].declared_line, support="PARTIAL",
            subject=domains[0] if len(domains) == 1 else "",
            evidence=[f"Isolation control: {s}" for s in signals]))
    return findings


@_register("UPF-050")
def _retention_supply_powers_down(model: PowerIntentModel):
    """Retention supply must be always-on.

    Without a netlist or an explicit supply-state table this is a PARTIAL
    check: we can only flag retention whose supply is not among the nets/sets
    declared at all (clearly wrong) and otherwise defer to the PST layer.
    """
    findings = []
    for ret in model.retentions:
        if ret.retention_supply:
            kind, _ = _supply_lookup(model, ret.retention_supply,
                                     getattr(ret, "scope", None))
            if kind is None:
                findings.append(Finding(
                    rule="UPF-050", severity="error",
                    message=f"Retention supply '{ret.retention_supply}' is not "
                            f"declared anywhere; cannot be always-on.",
                    line=ret.declared_line, subject=ret.domain))
            else:
                findings.append(Finding(
                    rule="UPF-050", severity="warning",
                    message=f"Retention supply '{ret.retention_supply}' always-on "
                            f"status must be confirmed against the PST / supply "
                            f"states (requires power-state analysis).",
                    line=ret.declared_line, support="PARTIAL",
                    subject=ret.domain))
    return findings


@_register("UPF-052")
def _retention_without_elements(model: PowerIntentModel):
    return [
        Finding(rule="UPF-052", severity="warning",
                message=f"set_retention for domain '{ret.domain}' references no "
                        f"retention elements (-elements empty).",
                line=ret.declared_line, subject=ret.domain)
        for ret in model.retentions
        if not ret.elements
    ]


def _retention_control_always_on(model: PowerIntentModel) -> set:
    return {
        name for name, attrs in model.port_attributes.items()
        if any("always_on" in a.lower() and "true" in a.lower() for a in attrs)
    }


@_register("UPF-051")
def _retention_control_not_always_on(model: PowerIntentModel):
    """Save/restore control must be driven by always-on logic."""
    findings = []
    always_on = _retention_control_always_on(model)
    for ret in model.retentions:
        for sig, label in ((ret.save_signal, "save"),
                           (ret.restore_signal, "restore")):
            if not sig:
                continue
            # Control may be a bare name or a ``{name sense}`` pair;
            # compare the signal name, not the raw token.
            name = _retention_signal_pair(sig)[0]
            if name and name not in always_on:
                findings.append(Finding(
                    rule="UPF-051", severity="warning",
                    message=f"Retention {label} control '{sig}' for domain "
                            f"'{ret.domain}' must be always-on; confirm it is "
                            f"not powered down.",
                    line=ret.declared_line, support="PARTIAL",
                    subject=ret.domain))
    return findings


def _retention_signal_pair(value: str) -> tuple:
    """Parse a retention control token that may be a bare name or a
    ``{name sense}`` pair (e.g. ``{save high}``) into (name, sense).
    Bare names have no explicit sense (None)."""
    v = value.strip()
    if v.startswith("{") and v.endswith("}"):
        inner = v[1:-1].strip()
        parts = inner.split()
        if len(parts) >= 2:
            return parts[0], parts[1]
        return parts[0], None
    return v, None


@_register("UPF-053")
def _retention_control_tied_constant(model: PowerIntentModel):
    """Save and restore driven by the same signal with the same sense can
    never toggle both roles.

    The canonical IEEE 1801 pattern uses one signal with opposite senses
    (``-save_signal {ret_en high} -restore_signal {ret_en low}``). Tying the
    same signal with the same sense - or the identical bare token - makes the
    control unable to sequence."""
    findings = []
    for ret in model.retentions:
        if not (ret.save_signal and ret.restore_signal):
            continue
        s_name, s_sense = _retention_signal_pair(ret.save_signal)
        r_name, r_sense = _retention_signal_pair(ret.restore_signal)
        if s_name == r_name:
            if s_sense is None and r_sense is None:
                # same bare signal for both roles - can never toggle
                findings.append(Finding(
                    rule="UPF-053", severity="warning",
                    message=f"Retention for domain '{ret.domain}' ties save and "
                            f"restore to the same signal '{s_name}' - the "
                            f"control can never sequence correctly.",
                    line=ret.declared_line, support="PARTIAL",
                    subject=ret.domain))
            elif s_sense == r_sense:
                findings.append(Finding(
                    rule="UPF-053", severity="error",
                    message=f"Retention for domain '{ret.domain}' drives save "
                            f"and restore from '{s_name}' with the same sense "
                            f"'{s_sense}' - the control can never sequence; "
                            f"use opposite senses (e.g. save high / restore "
                            f"low).",
                    line=ret.declared_line, subject=ret.domain))
    return findings


@_register("UPF-054")
def _retention_without_control(model: PowerIntentModel):
    """A retention with no save/restore/control can never be activated."""
    return [
        Finding(rule="UPF-054", severity="error",
                message=f"Retention for domain '{ret.domain}' has no "
                        f"set_retention_control (missing -save_signal / "
                        f"-restore_signal).",
                line=ret.declared_line, subject=ret.domain)
        for ret in model.retentions
        if not ret.save_signal and not ret.restore_signal
        and not ret.control_signal
    ]


@_register("UPF-060")
def _unnecessary_level_shifter(model: PowerIntentModel):
    """Equal-voltage crossings need no level shifter.

    When the shifter's domain voltage and at least one other domain voltage
    are known and equal, the shifter is unnecessary (warning). When voltages
    are unknown this stays an info-level advisory.
    """
    findings = []
    voltages: Dict[str, Optional[float]] = {
        dom.name: _domain_voltage(model, dom) for dom in model.domains.values()}
    for ls in model.level_shifters:
        v = voltages.get(ls.domain)
        if v is None:
            findings.append(Finding(
                rule="UPF-060", severity="info",
                message=f"Level shifter on domain '{ls.domain}' - verify the "
                        f"source/target voltages differ; equal voltages need no "
                        f"shifter.",
                line=ls.declared_line, support="PARTIAL",
                subject=ls.domain))
            continue
        for other, ov in voltages.items():
            if other == ls.domain or ov is None:
                continue
            if abs(v - ov) < 1e-9:
                findings.append(Finding(
                    rule="UPF-060", severity="warning",
                    message=f"Level shifter on domain '{ls.domain}' ({v}V) - "
                            f"domain '{other}' has equal voltage ({ov}V); the "
                            f"shifter is unnecessary.",
                    line=ls.declared_line, support="PARTIAL",
                    subject=ls.domain))
                break
    return findings


def _supply_voltage(model: PowerIntentModel, supply: str) -> Optional[float]:
    """Nominal ON voltage of a supply, if declared via add_port_state.

    Prefers the explicit ``ON`` state; otherwise falls back to the declared
    state carrying the highest positive voltage (so a non-``ON``-named on-state
    such as ``{VDD_1_8 1.8}`` or ``{NOM 1.8}`` is still detected). ``OFF``-like
    zero-volt states are excluded.
    """
    cands = [
        st for st in model.supply_states
        if st.parent == supply and st.voltage is not None
    ]
    if not cands:
        return None
    cands.sort(key=lambda s: (s.name.lower() != "on", -s.voltage))
    for st in cands:
        if st.voltage > 0:
            return st.voltage
    return None


def _domain_voltage(model: PowerIntentModel, dom) -> Optional[float]:
    """Voltage of a domain's primary power, if resolvable."""
    primary = _domain_primary_power(model, dom)
    if not primary:
        return None
    return _supply_voltage(model, primary)


@_register("UPF-061")
def _missing_level_shifter(model: PowerIntentModel):
    """Different-voltage crossings need a level shifter.

    When voltages are known and a switchable/voltage-different domain has no
    level shifter, flag it; otherwise defer to the PST/netlist layer.
    """
    findings = []
    ls_domains = {ls.domain for ls in model.level_shifters}
    voltages: Dict[str, Optional[float]] = {
        dom.name: _domain_voltage(model, dom) for dom in model.domains.values()}
    known = {n for n, v in voltages.items() if v is not None}
    if len(known) < 2:
        return findings
    checked: set = set()
    for dom in model.domains.values():
        v = voltages[dom.name]
        if v is None:
            continue
        for other in model.domains.values():
            if other.name == dom.name:
                continue
            pair = frozenset((dom.name, other.name))
            if pair in checked:
                continue
            checked.add(pair)
            ov = voltages[other.name]
            if ov is None or abs(v - ov) < 1e-9:
                continue
            # A real voltage difference exists between these domains.
            if dom.name not in ls_domains and other.name not in ls_domains:
                findings.append(Finding(
                    rule="UPF-061", severity="error",
                    message=f"Domains '{dom.name}' ({v}V) and '{other.name}' "
                            f"({ov}V) differ in voltage but neither declares a "
                            f"level shifter.",
                    line=dom.declared_line, support="PARTIAL",
                    subject=dom.name))
    return findings


@_register("UPF-062")
def _wrong_level_shifter_rule(model: PowerIntentModel):
    """low_to_high vs high_to_low must match the actual voltage direction.

    When the source/target voltages are known (either statically or across
    declared PST states), validate the declared rule.
    """
    findings = []
    voltages: Dict[str, Optional[float]] = {
        dom.name: _domain_voltage(model, dom) for dom in model.domains.values()}
    flagged_ls: set = set()
    for ls in model.level_shifters:
        dom = _domain_by_name(model, ls.domain, ls.scope)
        if dom is None:
            continue
        v = voltages.get(dom.name)
        if v is None:
            continue
        for other in model.domains.values():
            if other.name == dom.name:
                continue
            ov = voltages.get(other.name)
            if ov is None or abs(v - ov) < 1e-9:
                continue
            correct = "low_to_high" if v < ov else "high_to_low"
            if ls.rule != "both" and ls.rule != correct:
                findings.append(Finding(
                    rule="UPF-062", severity="error",
                    message=f"Level shifter on domain '{dom.name}' ({v}V) to "
                            f"'{other.name}' ({ov}V) declares rule "
                            f"'{ls.rule}' but needs '{correct}'.",
                    line=ls.declared_line, support="PARTIAL",
                    subject=ls.domain))
                flagged_ls.add((ls.domain, ls.declared_line))
                break

    for ev in analyze_pst_voltages(model):
        if ev.get("type") != "level_shifter_direction_mismatch":
            continue
        key = (ev["domain"], ev.get("line"))
        if key in flagged_ls:
            continue
        flagged_ls.add(key)
        findings.append(Finding(
            rule="UPF-062", severity="error",
            message=f"In PST '{ev['pst']}' state '{ev['state']}', level shifter "
                    f"on domain '{ev['domain']}' ({ev['voltage']}V) to "
                    f"'{ev['other_domain']}' ({ev['other_voltage']}V) declares "
                    f"rule '{ev['declared_rule']}' but needs "
                    f"'{ev['expected_rule']}'.",
            line=ev.get("line"), support="PARTIAL",
            subject=ev["domain"]))
    return findings


@_register("UPF-063")
def _ls_self_in_switchable(model: PowerIntentModel):
    """A level shifter at `self` in a switchable domain loses its supply."""
    findings = []
    switched = _switchable_outputs(model)
    for ls in model.level_shifters:
        if ls.location != "self":
            continue
        dom = _domain_by_name(model, ls.domain, ls.scope)
        if dom is None:
            continue
        primary = _domain_primary_power(model, dom)
        if primary and primary in switched:
            findings.append(Finding(
                rule="UPF-063", severity="error",
                message=f"Level shifter on domain '{ls.domain}' is located "
                        f"'self' but the domain's primary supply '{primary}' "
                        f"is switchable - the shifter would lose power.",
                line=ls.declared_line, subject=ls.domain))
    return findings


@_register("UPF-064")
def _ls_control_not_always_on(model: PowerIntentModel):
    """A level-shifter enable from set_level_shifter_control must be always-on."""
    findings = []
    always_on = {
        name for name, attrs in model.port_attributes.items()
        if any("always_on" in a.lower() and "true" in a.lower() for a in attrs)
    }
    for ls in model.level_shifters:
        if not ls.control_signal:
            continue
        if ls.control_signal in always_on:
            continue
        findings.append(Finding(
            rule="UPF-064", severity="warning",
            message=f"Level-shifter control '{ls.control_signal}' for domain "
                    f"'{ls.domain}' must be always-on; confirm it is not "
                    f"powered down.",
            line=ls.declared_line, support="PARTIAL", subject=ls.domain))
    return findings


# ---------------------------------------------------------------------------
# Layer 5 - Power switches
# ---------------------------------------------------------------------------

def _switch_control_always_on(model: PowerIntentModel) -> set:
    return _always_on_ports(model)


@_register("UPF-070")
def _switch_undefined_supply(model: PowerIntentModel):
    """A switch references a supply that is not declared anywhere."""
    findings = []
    known = set()
    for table in (model.supply_nets, model.supply_sets, model.supply_ports):
        known.update(obj.name for obj in table.values())
    for key, sw in model.switches.items():
        for ref, label in ((sw.input_supply, "input"),
                           (sw.output_supply, "output")):
            if ref and ref not in known:
                findings.append(Finding(
                    rule="UPF-070", severity="error",
                    message=f"Power switch '{sw.name}' references undefined "
                            f"{label} supply '{ref}'.",
                    line=sw.declared_line, subject=ref))
    return findings


@_register("UPF-071")
def _switch_control_not_always_on(model: PowerIntentModel):
    """Power-switch control must be always-on (never itself switched).

    Without a netlist the driver's domain is unknown; an explicit
    ``always_on true`` attribute is the only UPF-local proof. Aggregated per
    file: one finding listing every unproven control.
    """
    always_on = _switch_control_always_on(model)
    grouped: Dict[str, list] = {}
    for sw in model.switches.values():
        if not sw.control_port or sw.control_port in always_on:
            continue
        grouped.setdefault(sw.declared_file or "", []).append(sw)
    findings = []
    for switches in grouped.values():
        controls = sorted({s.control_port for s in switches})
        findings.append(Finding(
            rule="UPF-071", severity="warning",
            message=f"Power-switch control{'s' if len(controls) > 1 else ''} "
                    f"{', '.join(repr(c) for c in controls[:6])}"
                    f"{', ...' if len(controls) > 6 else ''} on "
                    f"{len(switches)} switch{'es' if len(switches) > 1 else ''} "
                    f"must be always-on; confirm none are powered down.",
            line=switches[0].declared_line, support="PARTIAL",
            subject=switches[0].name if len(switches) == 1 else "",
            evidence=[f"Power switch: {s.name} ({s.control_port})"
                      for s in switches]))
    return findings


@_register("UPF-072")
def _always_on_into_switchable(model: PowerIntentModel):
    """Always-on signals crossing into a switchable domain must be isolated.

    Without a netlist the crossing set is unknown; this is an advisory that
    the design owns always-on signals and switchable domains.
    """
    findings = []
    always_on = _switch_control_always_on(model)
    switched = _switchable_outputs(model)
    if not always_on or not switched:
        return findings
    for sig in sorted(always_on):
        findings.append(Finding(
            rule="UPF-072", severity="warning",
            message=f"Always-on signal '{sig}' may cross into a switchable "
                    f"domain; confirm isolation on the boundary.",
            line=None, support="NETLIST_REQUIRED"))
    return findings


@_register("UPF-073")
def _switch_output_unused(model: PowerIntentModel):
    """A switch output supply not consumed by any domain is dead.

    The whole point of a power switch is to gate the supply feeding a
    switchable domain. If no domain consumes the output, the switched supply
    is dead: either the domain is wired to the wrong net (power intent broken)
    or the switch is orphaned. Either way this is a real defect, not an
    advisory.
    """
    findings = []
    primaries = set()
    for dom in model.domains.values():
        p = _domain_primary_power(model, dom)
        if p:
            primaries.add(p)
    used = set(primaries)
    # A switch output may reach a domain primary through connect_supply_net:
    # the domain's primary is a supply port and the switch net is connected to
    # it (AnyCore wires each PD_x/VDD port from its switch net this way). The
    # model reduces connect targets to bare object names, so resolve each
    # target against the declared ports and credit the edge only when some
    # matching port is a domain primary that is not the switch's own input -
    # an output tied back to its input is a short, not a load.
    changed = True
    while changed:
        changed = False
        for key, net in model.supply_nets.items():
            names = {net.name, key, key.rsplit("/", 1)[-1]}
            if names & used:
                continue
            producers = [sw for sw in model.switches.values()
                         if sw.output_supply == net.name]
            inputs = {sw.input_supply for sw in producers if sw.input_supply}
            targets: set = set()
            for target in net.connected_to:
                t = target.strip("{}")
                targets.add(t)
                targets.update(k for k, p in model.supply_ports.items()
                               if p.name == t or k.rsplit("/", 1)[-1] == t)
            if (targets & used) - inputs:
                used.update(names)
                changed = True
    for key, sw in model.switches.items():
        if not sw.output_supply or sw.output_supply in used:
            continue
        ambiguous = _scope_ambiguous_primary(model, sw, primaries)
        if ambiguous:
            # The bare connect target matches a child-scope port that is a
            # domain primary, but it also matches the switch's own input.
            # Which object the edge names is not decidable from the model,
            # so this is an advisory, not a proven defect.
            findings.append(Finding(
                rule="UPF-073", severity="warning",
                message=f"Power switch '{sw.name}' output supply "
                        f"'{sw.output_supply}' could not be attributed to a "
                        f"power domain: its connect target is a bare name that "
                        f"also matches child-scope port(s) "
                        f"{', '.join(sorted(ambiguous))}; scope-qualified "
                        f"supply tracking is required to decide.",
                line=sw.declared_line, subject=sw.output_supply,
                support="PARTIAL"))
            continue
        findings.append(Finding(
            rule="UPF-073", severity="error",
            message=f"Power switch '{sw.name}' output supply "
                    f"'{sw.output_supply}' is not used by any power domain - "
                    f"the switchable domain is not powered by the switch "
                    f"output.",
            line=sw.declared_line, subject=sw.output_supply))
    return findings


def _scope_ambiguous_primary(model: PowerIntentModel, sw, used: set) -> set:
    """Child-scope ports that make a switch output's connect target ambiguous.

    ``connect_supply_net`` targets are reduced to bare object names, so
    ``connect_supply_net SW_OUT -ports {sub/VDD}`` and a tie-back to the
    switch's own ``VDD`` are both stored as ``VDD``. When the bare name also
    matches a port declared in a child scope and that name is a domain
    primary, "the output is unused" cannot be decided from the model.
    """
    net = next((n for n in model.supply_nets.values()
                if n.name == sw.output_supply), None)
    if net is None:
        return set()
    bare = {t.strip("{}") for t in net.connected_to}
    primary_bare = {p.rsplit("/", 1)[-1] for p in used}
    return {k for k, p in model.supply_ports.items()
            if "/" in k and p.name in bare and p.name in primary_bare}


@_register("UPF-076")
def _switch_missing_off_state(model: PowerIntentModel):
    """A power switch without an off-state can never power down its domain.

    The on-state alone makes the switchable supply always-on in effect: there
    is no declared state where the output is OFF. Without an off-state the
    domain cannot be gated, which defeats the purpose of the switch.
    """
    findings = []
    for key, sw in model.switches.items():
        if not sw.off_state:
            findings.append(Finding(
                rule="UPF-076", severity="error",
                message=f"Power switch '{sw.name}' declares an on-state but no "
                        f"off-state - the domain can never power down.",
                line=sw.declared_line))
    return findings


@_register("UPF-077")
def _switch_without_control(model: PowerIntentModel):
    """A power switch with no control port can never be toggled.

    IEEE 1801 switches are controlled through ``-control_port``; without one
    there is no signal that can turn the switch on or off, so the switchable
    domain cannot actually be gated.
    """
    findings = []
    for key, sw in model.switches.items():
        if not sw.control_port:
            findings.append(Finding(
                rule="UPF-077", severity="error",
                message=f"Power switch '{sw.name}' declares no control port - "
                        f"the switch can never be toggled.",
                line=sw.declared_line))
    return findings


@_register("UPF-078")
def _retention_without_supply(model: PowerIntentModel):
    """Retention on a switchable domain must name a retention supply.

    If the domain's own primary supply is a switched (non-always-on) supply,
    retention without an explicit always-on retention supply cannot preserve
    state through power-down.
    """
    findings = []
    switched = _switchable_outputs(model)
    for ret in model.retentions:
        if ret.retention_supply:
            continue
        dom = _domain_by_name(model, ret.domain, ret.scope)
        primary = _domain_primary_power(model, dom) if dom else None
        if primary and primary in switched:
            findings.append(Finding(
                rule="UPF-078", severity="error",
                message=f"Retention on switchable domain '{ret.domain}' names "
                        f"no retention supply - state cannot be preserved "
                        f"through power-down.",
                line=ret.declared_line, subject=ret.domain))
    return findings


@_register("UPF-079")
def _ls_threshold_out_of_range(model: PowerIntentModel):
    """A level-shifter threshold outside every known supply voltage is
    implausible for the crossing it is declared to serve.

    The threshold sits between the source and target rails; a threshold below
    or above all declared supply voltages cannot be a valid trip point for any
    known crossing.
    """
    findings = []
    known = [v for v in (_supply_voltage(model, s.name) for s in model.supply_nets.values())
             if v is not None]
    if not known:
        return findings
    lo, hi = min(known), max(known)
    for ls in model.level_shifters:
        if ls.threshold is None:
            continue
        if ls.threshold < lo - 1e-9 or ls.threshold > hi + 1e-9:
            findings.append(Finding(
                rule="UPF-079", severity="warning",
                message=f"Level shifter on domain '{ls.domain}' declares "
                        f"threshold {ls.threshold}V outside the known supply "
                        f"voltage range [{lo}V, {hi}V].",
                line=ls.declared_line, support="PARTIAL"))
    return findings


@_register("UPF-065")
def _ground_on_switched_supply(model: PowerIntentModel):
    """A domain's primary ground net must not be a power-switch output.

    The ground reference of a domain is, by definition, the always-on low
    rail. A switch output is a gated power rail: wiring it as the domain
    ground would float the reference when the switch opens.
    """
    findings = []
    switched = _switchable_outputs(model)
    for dom in model.domains.values():
        ground = dom.primary_supply_sets.get("primary_ground_net")
        if ground and ground in switched:
            findings.append(Finding(
                rule="UPF-065", severity="error",
                message=f"Domain '{dom.name}' uses switch output "
                        f"'{ground}' as primary ground - the ground reference "
                        f"must be an always-on low rail.",
                line=dom.declared_line))
    return findings


@_register("UPF-075")
def _switch_on_off_same_condition(model: PowerIntentModel):
    """A switch whose on and off state conditions are identical can never
    toggle - it is either always on or always off.

    ``-on_state {on {vdd} {pwr_en}}`` and
    ``-off_state {off {vdd} {pwr_en}}`` (same condition) mean both states
    are satisfied by the same control value: the switch cannot change state.
    """
    findings = []
    for key, sw in model.switches.items():
        on_cond = " ".join(sw.on_state_condition).strip()
        off_cond = " ".join(sw.off_state_condition).strip()
        if not on_cond or not off_cond:
            continue
        if on_cond == off_cond:
            findings.append(Finding(
                rule="UPF-075", severity="error",
                message=f"Power switch '{sw.name}' on-state condition "
                        f"'{on_cond}' is identical to its off-state condition "
                        f"- the switch can never toggle.",
                line=sw.declared_line))
    return findings


@_register("UPF-074")
def _switch_state_condition_without_control(model: PowerIntentModel):
    """A switch on/off state condition must reference its control port.

    A condition like ``{on vin {en}}`` keys the state to the enable; a
    condition that never mentions the control port cannot be driven by it.
    """
    findings = []
    for key, sw in model.switches.items():
        if not sw.control_port:
            continue
        for cond, label in ((sw.on_state_condition, "on"),
                            (sw.off_state_condition, "off")):
            if not cond:
                continue
            # The condition may name the control *signal* or its *role*: a
            # switch written as -control_port {ctrl en} with
            # -on_state {on_s vin {ctrl}} refers to the port by role, and
            # rejecting that would flag a correctly written switch.
            referenced = {sw.control_port}
            if sw.control_port_role:
                referenced.add(sw.control_port_role)
            if any(any(r in tok for r in referenced if r) for tok in cond):
                continue
            findings.append(Finding(
                rule="UPF-074", severity="warning",
                message=f"Power switch '{sw.name}' {label} state condition "
                        f"'{' '.join(cond)}' does not reference control port "
                        f"'{sw.control_port}'.",
                line=sw.declared_line))
    return findings


# ---------------------------------------------------------------------------
# Layer 2 - Reference integrity (model-level)
# ---------------------------------------------------------------------------

@_register("UPF-010")
def _undefined_supply_reference(model: PowerIntentModel):
    supply_kinds = ("net", "port", "set")
    defined = {k for k, v in model.definitions.items() if v["kind"] in supply_kinds}
    # A switch's supply ports (``SW/vout``, ``SW/vin``) are defined by
    # create_power_switch even though they are not in the definition table;
    # referencing them from add_port_state / the PST is legal IEEE 1801.
    switch_ports = _switch_supply_names(model)
    return [
        Finding(rule="UPF-010", severity="error",
                message=f"Supply '{r['name']}' is referenced but never defined "
                        f"as a net, port or set.",
                line=r["line"], support="VALIDATED",
                subject=r["name"])
        for r in model.references
        if r["kind"] == "supply" and r["key"] not in defined
        and r["name"] not in switch_ports
    ]


@_register("UPF-013")
def _duplicate_definition(model: PowerIntentModel):
    return [
        Finding(rule="UPF-013", severity="error",
                message=f"Duplicate definition of '{d['name']}' ({d['kind']}): "
                        f"previously defined at line {d['old_line']}.",
                line=d["new_line"], support="VALIDATED")
        for d in model.duplicate_definitions
    ]


@_register("UPF-014")
def _use_before_definition(model: PowerIntentModel):
    defined = {k: v["line"] for k, v in model.definitions.items()}
    return [
        Finding(rule="UPF-014", severity="warning",
                message=f"'{r['name']}' is used at line {r['line']} before its "
                        f"defining command (line {defined[r['key']]}).",
                line=r["line"], support="VALIDATED")
        for r in model.references
        if r["key"] in defined and defined[r["key"]] > r["line"]
    ]


def _scope_in_design(design, scope: str) -> bool:
    """True when *scope* names a node of the supplied design hierarchy.

    Absolute and relative spellings are equivalent in UPF, and the UPF design
    top may be a sub-instance of the netlist root (AnyCore's UPF top is
    ``coreTop`` under ``AnyCore_Chip``), so a target resolves when any
    instance path - or child node - ends with it. ``domain_instances`` applies
    the design context's own element normalization, so generate-array
    spellings (``PIPEREG[0].fs1fs2Reg``) match the collapsed netlist path
    (``PIPEREG/fs1fs2Reg``). Ambiguity is not an error here: a target that
    exists in several places still names a real scope.
    """
    target = (scope or "").strip().strip("/")
    if not target or target == ".":
        return True
    if design.domain_instances([target]):
        return True
    # A hierarchy node may have children without being an instance itself
    # (the netlist root), so the children index is checked as well.
    for parent in design.children:
        p = parent.strip("/")
        if p == target or p.endswith("/" + target):
            return True
    return False


@_register("UPF-016")
def _invalid_scope_target(model: PowerIntentModel):
    """set_scope names a scope that cannot be resolved.

    Without a netlist the historical advisory stands unchanged: scope
    resolution needs the design hierarchy. With a design context each target
    is verified against the hierarchy (:func:`_scope_in_design`), so only a
    genuinely absent scope is reported - aggregated into one advisory per
    source file instead of one per target.
    """
    design = model.design
    seen: set = set()
    unresolved: list = []
    for s in model.scope_changes:
        scope = s["scope"]
        if scope in (".", "") or scope == model.design_top or scope in seen:
            continue
        seen.add(scope)
        if design is not None and _scope_in_design(design, scope):
            continue
        unresolved.append(s)
    if design is None:
        return [Finding(
            rule="UPF-016", severity="warning",
            message=f"set_scope target '{s['scope']}' cannot be verified "
                    f"without a netlist (scope resolution needs "
                    f"design hierarchy).",
            line=s["line"], support="NETLIST_REQUIRED", subject=s["scope"])
            for s in unresolved]
    by_file: dict = {}
    for s in unresolved:
        by_file.setdefault(s.get("file") or "", []).append(s)
    findings = []
    for file in sorted(by_file):
        entries = by_file[file]
        targets = sorted({e["scope"] for e in entries})
        listed = ", ".join(f"'{t}'" for t in targets)
        findings.append(Finding(
            rule="UPF-016", severity="warning",
            message=f"set_scope target(s) {listed} do not exist in the "
                    f"design hierarchy (checked against the supplied "
                    f"netlist).",
            file=file, line=entries[0]["line"],
            support="NETLIST_REQUIRED", subject=targets[0]))
    return findings


@_register("UPF-012")
def _undefined_instance(model: PowerIntentModel):
    """Bad instance paths - deterministic subset only.

    Without a netlist the engine cannot resolve instance names, so most of this
    rule is deferred to a netlist-aware layer. A leading wildcard or an empty
    element token is unambiguously unresolvable and is flagged here.
    """
    findings = []
    for dom in model.domains.values():
        for el in dom.elements:
            if el.startswith("*") or not el.strip():
                findings.append(Finding(
                    rule="UPF-012", severity="warning",
                    message=f"Instance path '{el}' in domain '{dom.name}' does "
                            f"not resolve.",
                    line=dom.declared_line))
    return findings


@_register("UPF-015")
def _circular_dependency(model: PowerIntentModel):
    """Detectable supply/connect cycles (deterministic subset).

    A supply set whose power/ground function references itself, or a net that
    connects to itself, is a hard dependency cycle.
    """
    findings = []
    for key, s in model.supply_sets.items():
        for role, ref in s.functions.items():
            if ref == s.name:
                findings.append(Finding(
                    rule="UPF-015", severity="warning",
                    message=f"Supply set '{s.name}' has a circular "
                            f"{role} function referencing itself.",
                    line=s.declared_line))
    for net in model.supply_nets.values():
        port_names = {p.name for p in model.supply_ports.values()}
        for target in net.connected_to:
            if target == net.name and net.name not in port_names:
                findings.append(Finding(
                    rule="UPF-015", severity="warning",
                    message=f"Supply net '{net.name}' connects to itself "
                            f"(dependency cycle).",
                    line=net.declared_line))
                break
    return findings


@_register("UPF-011")
def _undefined_domain_references(model: PowerIntentModel):
    referenced = set()
    for iso in model.isolation:
        if iso.domain:
            referenced.add(iso.domain)
    for ls in model.level_shifters:
        if ls.domain:
            referenced.add(ls.domain)
    for ret in model.retentions:
        if ret.domain:
            referenced.add(ret.domain)
    defined = {d.name for d in model.domains.values()}
    return [
        Finding(rule="UPF-011", severity="error",
                message=f"Power domain '{name}' is referenced by a strategy but "
                        f"never created.",
                support="VALIDATED", subject=name)
        for name in sorted(referenced - defined)
    ]


# ---------------------------------------------------------------------------
# Layer 6 - Design-aware (UPF-080…084, requires a design context)
# ---------------------------------------------------------------------------
# These rules are silent unless the model carries a DesignContext (netlist
# snapshot). Without it, the honest support boundary reports NETLIST_REQUIRED.

def _design(model: PowerIntentModel):
    d = getattr(model, "design", None)
    if d is None:
        return None
    # tolerate a plain dict context for the web/tests path
    if isinstance(d, dict):
        from ..design.design_context import DesignContext

        return DesignContext.from_dict(d)
    return d


def _design_scope_exists(design, scope: Optional[str]) -> bool:
    """True when ``scope`` names a real place in the design hierarchy.

    The root scope always exists. A child scope resolves through the
    scope-qualified views (``children`` / ``scoped_instances``) added by the
    structural netlist parser; the flat instance view is a fallback for old
    flat snapshots. Nothing is assumed when the design is empty.
    """
    s = (scope or ".").strip().strip("/")
    if s in ("", "."):
        return True
    children = getattr(design, "children", None) or {}
    scoped = getattr(design, "scoped_instances", None) or {}
    if s in children or s in scoped:
        return True
    for path in scoped:
        if path == s or path.startswith(s + "/") or path.endswith("/" + s) \
                or ("/" + s + "/") in ("/" + path + "/"):
            return True
    flat = getattr(design, "instances", None) or {}
    if s in flat:
        return True
    return s.rsplit("/", 1)[-1] in flat


def _element_parts(element: str) -> List[str]:
    """UPF element path split at every hierarchical separator.

    UPF writes generate-array scopes as ``INST_LOOP[0].ram_instance`` - the dot
    is a scope separator, exactly like ``/``. Splitting on both keeps the
    relative tails usable as lookup candidates; each candidate is normalized
    again by ``DesignContext`` (indices dropped), so no index handling is
    duplicated here.
    """
    return [p for p in re.split(r"[/.]", (element or "").strip().strip("/"))
            if p]


def _scoped_suffix_matches(design, target: str) -> List[str]:
    """Scoped instance paths whose normalized path is/ends with ``target``.

    Mirrors ``DesignContext``'s scoped matching (exact normalized path first,
    then a hierarchy suffix) but returns the actual paths, so callers can look
    up the resolved :class:`Instance`. Sorted - deterministic by construction.
    """
    from ..design.design_context import _normalize_element

    norm = _normalize_element(target)
    if not norm:
        return []
    matches: List[str] = []
    for path in sorted(getattr(design, "scoped_instances", {}) or {}):
        candidate = _normalize_element(path)
        if candidate == norm or candidate.endswith("/" + norm):
            matches.append(path)
    return matches


def _resolved_element_paths(design, dom, element: str) -> List[str]:
    """Design paths a domain element resolves to, block scope first.

    A block-level UPF names instances relative to the block
    (``fs1fs2/PIPEREG[1].fs1fs2Reg``) while the design context may be the whole
    core (``AnyCore_Chip/coreTop/fs1fs2/...``). Resolution therefore tries, in
    order, and an element only counts as absent when every candidate fails:

    1. the domain's own scope via ``DesignContext.resolve`` - it walks
       child -> parent -> top, so a block UPF loaded at any hierarchy level
       still finds its instances;
    2. the bare/flat lookup (flat instance map and exact scoped path);
    3. suffix matching, longest relative tail first - but never reduced to the
       bare leaf, which alone would match any same-named instance elsewhere.
    """
    paths: List[str] = []

    def add(path: Optional[str]) -> None:
        if path and path not in paths:
            paths.append(path)

    scope = getattr(dom, "scope", ".") or "."
    add(design.resolve(scope, element))
    if paths:
        return paths
    if element in (getattr(design, "instances", {}) or {}):
        add(element)
    for path in _scoped_suffix_matches(design, element):
        add(path)
    if paths:
        return paths
    parts = _element_parts(element)
    for i in range(1, len(parts) - 1):
        for path in _scoped_suffix_matches(design, "/".join(parts[i:])):
            add(path)
        if paths:
            break
    return paths


def _domain_design_instances(design, dom) -> List[tuple]:
    """``(path, Instance)`` pairs named by a domain's -elements, deduped.

    Uses :func:`_resolved_element_paths` so block-scoped elements resolve
    against the wider design, and keys by the resolved path so two elements
    naming the same instance (or one instance reached twice) count once.
    """
    found: Dict[str, object] = {}
    for element in dom.elements:
        for path in _resolved_element_paths(design, dom, element):
            inst = ((getattr(design, "instances", {}) or {}).get(path)
                    or (getattr(design, "scoped_instances", {}) or {}).get(path))
            if inst is not None:
                found.setdefault(path, inst)
    return sorted(found.items())


@_register("UPF-080")
def _unknown_element_instance(model: PowerIntentModel):
    design = _design(model)
    if design is None:
        return []
    findings = []
    seen: set = set()
    for dom in model.domains.values():
        for el in dom.elements:
            if (dom.name, el) in seen:
                continue
            seen.add((dom.name, el))
            if _resolved_element_paths(design, dom, el):
                continue
            findings.append(Finding(
                rule="UPF-080", severity="warning",
                message=f"Instance '{el}' in domain '{dom.name}' does not "
                        f"exist in the netlist.",
                line=dom.declared_line, subject=dom.name))
    return findings


@_register("UPF-081")
def _unknown_control_signal(model: PowerIntentModel):
    design = _design(model)
    if design is None:
        return []
    findings = []
    for iso in model.isolation:
        if iso.control_signal and not design.has_signal(iso.control_signal):
            findings.append(Finding(
                rule="UPF-081", severity="warning",
                message=f"Isolation control signal '{iso.control_signal}' for "
                        f"domain '{iso.domain}' is not in the design.",
                line=iso.declared_line))
    for ret in model.retentions:
        # IEEE 1801 writes these as '{sig sense}'. The design holds the bare
        # signal, so the polarity must be split off before lookup — otherwise
        # the literal '{ret_en high}' can never match and a real signal is
        # reported as absent from the design.
        for sig, name in ((ret.save_signal, ret.save_signal_name),
                          (ret.restore_signal, ret.restore_signal_name)):
            if sig and not design.has_signal(name or sig):
                findings.append(Finding(
                    rule="UPF-081", severity="warning",
                    message=f"Retention signal '{name or sig}' for domain "
                            f"'{ret.domain}' is not in the design.",
                    line=ret.declared_line))
    for sw in model.switches.values():
        if sw.control_port and not design.has_signal(sw.control_port):
            findings.append(Finding(
                rule="UPF-081", severity="warning",
                message=f"Switch control '{sw.control_port}' is not in the "
                        f"design.",
                line=sw.declared_line))
    return findings


def _glob_match(candidate: str, pattern: str) -> bool:
    """Match ``candidate`` against a glob pattern with ``*``/``?`` (literal ``[]``)."""
    regex = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return bool(re.match(regex, candidate))


def _matches_target(candidate: str, pattern: str) -> bool:
    """Match an instance or signal name against a UPF element/wildcard pattern."""
    p = (pattern or "").strip()
    if not p or not candidate:
        return False
    bare = candidate.rsplit("/", 1)[-1]
    base = bare.split("[", 1)[0]
    if (
        candidate == p
        or bare == p
        or ("[" not in p and base == p)
    ):
        return True
    if "*" in p or "?" in p:
        return _glob_match(candidate, p) or _glob_match(bare, p)
    return False


def _elements_match(candidates: List[str], elements: List[str],
                    exclude_elements: List[str]) -> bool:
    """Return True if candidates satisfy -elements and are not in -exclude_elements."""
    if exclude_elements and any(
        _matches_target(c, pat) for c in candidates for pat in exclude_elements
    ):
        return False
    if not elements:
        return True
    return any(_matches_target(c, pat) for c in candidates for pat in elements)


def _applies_to_tokens(applies_to: str, default: str) -> set:
    raw = (applies_to or "").strip().lower()
    if not raw:
        return {default}
    tokens = set()
    for tok in raw.replace(",", " ").split():
        tokens.add("inout" if tok == "inouts" else tok)
    return tokens or {default}


def _strategy_targets_domain(strategy, dom) -> bool:
    """True when a strategy's ``-domain`` names ``dom`` (scoped identity).

    Strategies store the bare ``-domain`` string; the model keys domains with
    their scope. The strategy's own scope is tried first, and a bare-name
    match is accepted only for a top-scope domain - so a strategy in scope A
    never covers a same-named domain in scope B.
    """
    ref = getattr(strategy, "domain", "") or ""
    if not ref or dom is None:
        return False
    if ref == dom.name:
        return True
    scope = (getattr(strategy, "scope", ".") or ".").strip().strip("/")
    if scope not in ("", "."):
        return f"{scope}/{ref}" == dom.name
    # At the top scope the bare reference already failed the exact match; it
    # must not fall through to a same-named domain nested in a child scope.
    return False


def _isolation_covers_crossing(iso, src_dom, dst_dom, sig: str,
                               driver: str, recv: Optional[str]) -> bool:
    tokens = _applies_to_tokens(getattr(iso, "applies_to", ""), "outputs")
    excl = getattr(iso, "exclude_elements", []) or []
    # -source / -sink restrict which side of the boundary the strategy covers;
    # with neither given, -applies_to decides (historical behavior).
    wants_source = bool(getattr(iso, "source", False)) or \
        not bool(getattr(iso, "sink", False))
    wants_sink = bool(getattr(iso, "sink", False)) or \
        not bool(getattr(iso, "source", False))
    if wants_source and _strategy_targets_domain(iso, src_dom) \
            and tokens & {"outputs", "inout", "both"}:
        if _elements_match([sig, driver], iso.elements, excl):
            return True
    if wants_sink and dst_dom is not None \
            and _strategy_targets_domain(iso, dst_dom) \
            and tokens & {"inputs", "inout", "both"}:
        cands = [sig, recv] if recv else [sig]
        if _elements_match(cands, iso.elements, excl):
            return True
    return False


def _level_shifter_covers_crossing(ls, src_dom, dst_dom, sig: str,
                                   driver: str, recv: Optional[str]) -> bool:
    tokens = _applies_to_tokens(getattr(ls, "applies_to", ""), "both")
    excl = getattr(ls, "exclude_elements", []) or []
    if _strategy_targets_domain(ls, src_dom) \
            and tokens & {"outputs", "inout", "both"}:
        if _elements_match([sig, driver], ls.elements, excl):
            return True
    if dst_dom is not None and _strategy_targets_domain(ls, dst_dom) \
            and tokens & {"inputs", "inout", "both"}:
        cands = [sig, recv] if recv else [sig]
        if _elements_match(cands, ls.elements, excl):
            return True
    return False


@_register("UPF-082")
def _uncovered_crossing(model: PowerIntentModel):
    """Endpoint-based crossing check.

    Uses the design context's signal map (driver -> receivers) and primary
    ports. A signal leaving a switchable domain needs an isolation strategy
    covering that signal/element (respecting -elements, -exclude_elements, and
    -applies_to); a signal crossing between domains with differing declared
    voltages needs a covering level-shifter strategy.
    """
    design = _design(model)
    if design is None:
        return []
    switched = _switchable_outputs(model)
    dom_voltages = {dom.name: _domain_voltage(model, dom)
                    for dom in model.domains.values()}
    design_ports = set(getattr(design, "ports", []) or [])
    port_dirs = dict(getattr(design, "port_directions", {}) or {})

    findings = []
    dom_by_instance = {}
    for dom in model.domains.values():
        excl = getattr(dom, "exclude_elements", []) or []
        for el in dom.elements:
            if not _elements_match([el], [], excl):
                continue
            dom_by_instance[el] = dom
        for path, inst in _domain_design_instances(design, dom):
            if not _elements_match([inst.name], [], excl):
                continue
            dom_by_instance.setdefault(inst.name, dom)
            dom_by_instance.setdefault(path, dom)

    for sig, conn in sorted(design.signals.items()):
        driver = conn.get("driver")
        src = dom_by_instance.get(driver)
        if src is None:
            continue
        primary = _domain_primary_power(model, src)
        src_switchable = primary in switched or any(
            _strategy_targets_domain(iso, src) for iso in model.isolation)
        v_src = dom_voltages.get(src.name)
        receivers = conn.get("receivers", [])

        # Primary output port crossing driven by a switchable domain.
        if not receivers and sig in design_ports:
            pdir = port_dirs.get(sig, "output")
            if pdir in ("output", "inout", "unknown") and src_switchable:
                covered_iso = any(
                    _isolation_covers_crossing(iso, src, None, sig, driver, None)
                    for iso in model.isolation
                )
                if not covered_iso:
                    findings.append(Finding(
                        rule="UPF-082", severity="warning",
                        message=f"Primary output '{sig}' crosses out of "
                                f"switchable domain '{src.name}' without "
                                f"isolation coverage.",
                        line=src.declared_line))
            continue

        iso_flagged = False
        ls_flagged = False
        for recv in receivers:
            dst = dom_by_instance.get(recv)
            if dst is None or dst.name == src.name:
                continue
            if src_switchable and not iso_flagged:
                if not any(
                    _isolation_covers_crossing(iso, src, dst, sig, driver, recv)
                    for iso in model.isolation
                ):
                    findings.append(Finding(
                        rule="UPF-082", severity="warning",
                        message=f"Signal '{sig}' crosses from switchable "
                                f"domain '{src.name}' to '{dst.name}' "
                                f"without isolation coverage.",
                        line=src.declared_line))
                    iso_flagged = True
            v_dst = dom_voltages.get(dst.name)
            if (not ls_flagged and v_src is not None and v_dst is not None
                    and abs(v_src - v_dst) >= 1e-9):
                if not any(
                    _level_shifter_covers_crossing(ls, src, dst, sig, driver, recv)
                    for ls in model.level_shifters
                ):
                    findings.append(Finding(
                        rule="UPF-082", severity="warning",
                        message=f"Signal '{sig}' crosses between differing "
                                f"voltages '{src.name}' ({v_src}V) and "
                                f"'{dst.name}' ({v_dst}V) without "
                                f"level-shifter coverage.",
                        line=src.declared_line))
                    ls_flagged = True
    return findings


@_register("UPF-083")
def _retention_coverage_gap(model: PowerIntentModel):
    """Sequential elements without retention, and over-retention on combinational cells.

    Uses the design context to know which instances are sequential. Supports
    whole-domain retention (empty ``-elements``), explicit ``-elements``, and
    ``-exclude_elements``. Also flags over-retention when a strategy explicitly
    names a non-sequential instance.

    Coverage gaps are aggregated: one finding per (domain, reason) carrying the
    count and up to three example instance paths, instead of one finding per
    sequential instance. A domain with no retention strategy at all gets a
    single advisory; a domain whose strategies cover every sequential element
    stays silent. Elements resolve block-scope-first (see
    :func:`_resolved_element_paths`), so a block UPF validated against the
    whole-core RTL is not reported as uncovered merely because the block sits
    under a hierarchy prefix.
    """
    design = _design(model)
    if design is None:
        return []
    findings = []
    switched = _switchable_outputs(model)
    rets_by_domain: Dict[str, list] = {}
    for ret in model.retentions:
        for dom in model.domains.values():
            if _strategy_targets_domain(ret, dom):
                rets_by_domain.setdefault(dom.name, []).append(ret)

    for dom in model.domains.values():
        if not dom.elements:
            continue
        dom_excl = getattr(dom, "exclude_elements", []) or []
        insts = [
            (path, inst) for path, inst in _domain_design_instances(design, dom)
            if _elements_match([inst.name], [], dom_excl)
        ]
        seq = [(path, inst) for path, inst in insts if inst.sequential]
        dom_rets = rets_by_domain.get(dom.name, [])
        primary = _domain_primary_power(model, dom)
        retention_worthy = (bool(dom_rets)
                            or (primary is not None and primary in switched))
        if seq and retention_worthy:
            uncovered: List[str] = []
            for path, inst in seq:
                covered = any(
                    _elements_match(
                        [inst.name], ret.elements,
                        getattr(ret, "exclude_elements", []) or [],
                    )
                    for ret in dom_rets
                )
                if not covered:
                    uncovered.append(path)
            if uncovered:
                uncovered = sorted(uncovered)
                examples = ", ".join(uncovered[:3])
                if len(uncovered) > 3:
                    examples += ", ..."
                if dom_rets:
                    message = (
                        f"{len(uncovered)} sequential instance(s) in domain "
                        f"'{dom.name}' are not covered by retention "
                        f"(e.g. {examples}).")
                else:
                    message = (
                        f"No retention strategy covers {len(uncovered)} "
                        f"sequential instance(s) in domain '{dom.name}' "
                        f"(e.g. {examples}).")
                findings.append(Finding(
                    rule="UPF-083", severity="warning", message=message,
                    line=dom.declared_line, subject=dom.name,
                    evidence=[f"Uncovered sequential instance: {p}"
                              for p in uncovered[:8]]))

        # Over-retention: explicit -elements targeting non-sequential instances.
        non_seq = [(path, inst) for path, inst in insts if not inst.sequential]
        seen_over: set = set()
        for ret in dom_rets:
            if not ret.elements:
                continue
            ret_excl = getattr(ret, "exclude_elements", []) or []
            for path, inst in non_seq:
                key = (path, ret.declared_line, ret.domain)
                if key in seen_over:
                    continue
                if _elements_match([inst.name], ret.elements, ret_excl):
                    seen_over.add(key)
                    findings.append(Finding(
                        rule="UPF-083", severity="warning",
                        message=f"Retention strategy on domain '{dom.name}' "
                                f"explicitly targets non-sequential instance "
                                f"'{path}' (over-retention).",
                        line=ret.declared_line or dom.declared_line,
                        subject=dom.name))
    return findings


@_register("UPF-084")
def _library_pg_mismatch(model: PowerIntentModel):
    """UPF primary supply vs liberty PG pins.

    For each domain element whose module declares PG pins in the design
    context, the domain's primary power/ground must appear among them
    (case-insensitive - PG pin names are conventionally uppercase).
    """
    design = _design(model)
    if design is None:
        return []
    findings = []
    for dom in model.domains.values():
        primary = _domain_primary_power(model, dom)
        if primary is None:
            continue
        for _path, inst in _domain_design_instances(design, dom):
            pins = design.pg_pins.get(inst.module)
            if pins is None or not pins:
                continue
            if primary.lower() not in {p.lower() for p in pins}:
                findings.append(Finding(
                    rule="UPF-084", severity="warning",
                    message=f"Primary supply '{primary}' of domain '{dom.name}' "
                            f"is not among the PG pins of '{inst.module}' "
                            f"({', '.join(pins)}).",
                    line=dom.declared_line))
    return findings


# ---------------------------------------------------------------------------
# Layer 5 - Repeater strategies (UPF-090…094)
# ---------------------------------------------------------------------------

def _repeater_always_on(model: PowerIntentModel) -> set:
    return {
        name for name, attrs in model.port_attributes.items()
        if any("always_on" in a.lower() and "true" in a.lower() for a in attrs)
    }


@_register("UPF-090")
def _repeater_supply_not_always_on(model: PowerIntentModel):
    """The repeater supply must be always-on so re-driven signals stay defined."""
    findings = []
    for rep in model.repeaters:
        if not rep.repeater_supply:
            continue
        kind, _ = _supply_lookup(model, rep.repeater_supply,
                                 getattr(rep, "scope", None))
        if kind is None:
            findings.append(Finding(
                rule="UPF-090", severity="error",
                message=f"Repeater supply '{rep.repeater_supply}' for domain "
                        f"'{rep.domain}' is not declared anywhere; cannot be "
                        f"always-on.",
                line=rep.declared_line))
        else:
            findings.append(Finding(
                rule="UPF-090", severity="warning",
                message=f"Repeater supply '{rep.repeater_supply}' for domain "
                        f"'{rep.domain}' always-on status must be confirmed "
                        f"against the PST / supply states.",
                line=rep.declared_line, support="PARTIAL"))
    return findings


@_register("UPF-091")
def _repeater_control_not_always_on(model: PowerIntentModel):
    """Repeater enable must be driven by always-on logic."""
    findings = []
    always_on = _repeater_always_on(model)
    for rep in model.repeaters:
        sig = rep.control_signal or rep.signal
        if not sig:
            continue
        if sig in always_on:
            continue
        findings.append(Finding(
            rule="UPF-091", severity="warning",
            message=f"Repeater control '{sig}' for domain '{rep.domain}' must "
                    f"be always-on; confirm it is not powered down.",
            line=rep.declared_line, support="PARTIAL"))
    return findings


@_register("UPF-092")
def _repeater_self_in_switchable(model: PowerIntentModel):
    """A repeater located `self` in a switchable domain loses its supply."""
    findings = []
    switched = _switchable_outputs(model)
    for rep in model.repeaters:
        if rep.location != "self":
            continue
        dom = _domain_by_name(model, rep.domain, getattr(rep, "scope", None))
        if dom is None:
            continue
        primary = _domain_primary_power(model, dom)
        if primary and primary in switched:
            findings.append(Finding(
                rule="UPF-092", severity="error",
                message=f"Repeater on domain '{rep.domain}' is located 'self' "
                        f"but the domain's primary supply '{primary}' is "
                        f"switchable - the repeater would lose power.",
                line=rep.declared_line))
    return findings


@_register("UPF-093")
def _repeater_without_elements(model: PowerIntentModel):
    return [
        Finding(rule="UPF-093", severity="warning",
                message=f"set_repeater for domain '{rep.domain}' references no "
                        f"repeater elements (-elements empty).",
                line=rep.declared_line)
        for rep in model.repeaters
        if not rep.elements
    ]


@_register("UPF-094")
def _repeater_without_control(model: PowerIntentModel):
    """A repeater with no enable signal can never be driven."""
    return [
        Finding(rule="UPF-094", severity="error",
                message=f"Repeater for domain '{rep.domain}' has no "
                        f"set_repeater_control (missing -repeater_signal).",
                line=rep.declared_line)
        for rep in model.repeaters
        if not rep.signal and not rep.control_signal
    ]


# ---------------------------------------------------------------------------
# Hierarchical UPF (UPF-095…097) - promotion/demotion + composition
# ---------------------------------------------------------------------------

@_register("UPF-095")
def _promoted_entity_not_defined(model: PowerIntentModel):
    """A promoted supply/domain must be defined in the child scope."""
    findings = []
    for ev in model.hierarchy_events:
        if ev["op"] != "promote" or not ev["name"]:
            continue
        key = model.scope_key(ev["name"], ev["scope"])
        if key in model.definitions:
            continue
        # tolerate a bare-name definition match (top-scope promotion)
        if any(d["kind"] in ("net", "port", "set", "domain")
               for dk, d in model.definitions.items() if dk == ev["name"]):
            continue
        findings.append(Finding(
            rule="UPF-095", severity="error",
            message=f"upf_promote references '{ev['name']}' which is not "
                    f"defined in scope '{ev['scope']}'.",
            line=ev["line"]))
    return findings


@_register("UPF-096")
def _demotion_not_verifiable(model: PowerIntentModel):
    design = _design(model)
    findings = []
    for ev in model.hierarchy_events:
        if ev["op"] != "demote" or not ev["name"]:
            continue
        scope = ev["scope"]
        if design is None:
            findings.append(Finding(
                rule="UPF-096", severity="warning",
                message=f"upf_demote of '{ev['name']}' at scope '{scope}' "
                        f"cannot be verified without a netlist (scope "
                        f"resolution needs design hierarchy).",
                line=ev["line"], support="NETLIST_REQUIRED"))
            continue
        resolved = None
        if hasattr(design, "resolve"):
            resolved = design.resolve(scope, ev["name"])
        if _design_scope_exists(design, scope) or resolved:
            findings.append(Finding(
                rule="UPF-096", severity="info", support="VALIDATED",
                message=f"upf_demote of '{ev['name']}' at scope '{scope}': "
                        f"scope resolves in the design hierarchy"
                        + (f" as '{resolved}'" if resolved else "")
                        + "; the demotion target was checked against it.",
                line=ev["line"]))
        else:
            findings.append(Finding(
                rule="UPF-096", severity="warning",
                message=f"upf_demote of '{ev['name']}' at scope '{scope}' "
                        f"cannot be verified: scope '{scope}' is not in the "
                        f"design hierarchy.",
                line=ev["line"], support="NETLIST_REQUIRED"))
    return findings


@_register("UPF-097")
def _hierarchical_composition_unverified(model: PowerIntentModel):
    design = _design(model)
    findings = []
    if design is None and model.load_upf_events:
        # No netlist: every composition is unverifiable for the same reason.
        # One advisory per file, not one per load_upf event.
        scopes = sorted({ev.get("child_scope") or ev.get("scope") or "."
                         for ev in model.load_upf_events})
        findings.append(Finding(
            rule="UPF-097", severity="warning",
            message=f"{len(model.load_upf_events)} load_upf composition(s) at "
                    f"scope(s) {', '.join(repr(s) for s in scopes[:6])}"
                    f"{', ...' if len(scopes) > 6 else ''} compose hierarchical "
                    f"UPF; cross-scope resolution cannot be verified without "
                    f"a netlist.",
            line=model.load_upf_events[0]["line"],
            support="NETLIST_REQUIRED",
            evidence=[f"load_upf: {ev.get('loaded') or 'child UPF'} at "
                      f"{ev.get('scope') or '.'}"
                      for ev in model.load_upf_events]))
    for ev in ([] if design is None else model.load_upf_events):
        child_scope = ev.get("child_scope") or ev.get("scope") or "."
        if not _design_scope_exists(design, child_scope):
            findings.append(Finding(
                rule="UPF-097", severity="warning",
                message=f"load_upf composes '{ev.get('loaded') or 'child UPF'}' "
                        f"at scope '{child_scope}', which is not in the design "
                        f"hierarchy - cross-scope resolution remains unverified.",
                line=ev["line"], support="NETLIST_REQUIRED"))
        else:
            findings.append(Finding(
                rule="UPF-097", severity="info", support="VALIDATED",
                message=f"load_upf composes '{ev.get('loaded') or 'child UPF'}' "
                        f"at scope '{child_scope}', which resolves in the design "
                        f"hierarchy; the composition scope was checked.",
                line=ev["line"]))
    for comp in analyze_pst_composition(model):
        parent_row = (f"PST '{comp['parent_pst']}' state "
                      f"'{comp['parent_state']}'" if comp.get("parent_state")
                      else f"PST '{comp['parent_pst']}' (no row of that name)")
        findings.append(Finding(
            rule="UPF-097", severity="error", support="VALIDATED",
            message=f"PST '{comp['pst']}' state '{comp['state']}' sets "
                    f"'{comp['supply']}' ON in scope '{comp['scope']}', but its "
                    f"mapped parent supply '{comp['mapped_parent']}' is "
                    f"'{comp['parent_value']}' in {parent_row} - inconsistent "
                    f"hierarchical composition.",
            line=comp.get("line"), subject=comp["supply"]))
    return findings


# ---------------------------------------------------------------------------
# Supply equivalence / library mapping (UPF-098)
# ---------------------------------------------------------------------------

@_register("UPF-098")
def _equivalent_supply_undefined(model: PowerIntentModel):
    """Both sides of a set_equivalent must resolve to declared supplies."""
    findings = []
    known = set()
    for table in (model.supply_nets, model.supply_sets, model.supply_ports):
        known.update(obj.name for obj in table.values())
    for eq in model.equivalences:
        for name in eq["names"]:
            if name and name not in known:
                findings.append(Finding(
                    rule="UPF-098", severity="error",
                    message=f"set_equivalent references undefined supply "
                            f"'{name}'.",
                    line=eq["line"]))
    return findings


# ---------------------------------------------------------------------------
# Hierarchical supply mapping (UPF-099) and load_upf provenance (UPF-100)
# ---------------------------------------------------------------------------

@_register("UPF-099")
def _supply_map_reference_undefined(model: PowerIntentModel):
    """Both sides of a load_upf -supply map must resolve to declared supplies.

    The local side is declared in the child scope (which the loader is about
    to compose); the parent side must already exist at the scope load_upf
    executes in. Each side is resolved as ``(scope, name)`` - never against a
    flat set of bare names - so two same-named supplies in different scopes
    cannot satisfy each other. Resolution walks up to enclosing scopes exactly
    like UPF scoping, but never sideways into a sibling scope.
    """
    findings = []
    for m in model.supply_maps:
        local = m.get("local")
        parent = m.get("parent")
        if not local or not parent:
            continue
        parent_scope = m.get("scope") or "."
        local_scope = m.get("local_scope") or parent_scope
        local_key = _resolve_supply_key(model, local_scope, local)
        parent_key = _resolve_supply_key(model, parent_scope, parent)
        if local_key is not None and parent_key is not None:
            continue
        missing = []
        if local_key is None:
            missing.append(f"local '{local}' not defined in child scope "
                           f"'{local_scope}'")
        if parent_key is None:
            missing.append(f"parent '{parent}' not defined in scope "
                           f"'{parent_scope}'")
        findings.append(Finding(
            rule="UPF-099", severity="error",
            message=f"load_upf -supply maps '{local}' -> '{parent}' but "
                    f"{'; '.join(missing)} (net/port/set).",
            line=m.get("line")))
    return findings


@_register("UPF-100")
def _loaded_upf_missing(model: PowerIntentModel):
    """load_upf names a child UPF file; flag when the file is not part of the
    validated input set (missing child = unresolved hierarchy).

    Grouped per child file: loading the same child at six scopes is one fact
    ("this child is not in the input set"), reported once with its reference
    count and scopes - not six identical findings.
    """
    names = model.record_file_names
    groups: Dict[str, list] = {}
    for ev in model.load_upf_events:
        loaded = ev.get("loaded")
        if not loaded:
            continue
        present = loaded in names or loaded.rsplit("/", 1)[-1] in names
        if not present:
            groups.setdefault(loaded, []).append(ev)
    findings = []
    for loaded, events in groups.items():
        scopes = sorted(
            {e.get("child_scope") or e.get("scope") or "." for e in events})
        suffix = ""
        if len(events) > 1:
            suffix = (f" - {len(events)} references at scopes "
                      f"{', '.join(repr(s) for s in scopes[:4])}"
                      f"{', ...' if len(scopes) > 4 else ''}")
        findings.append(Finding(
            rule="UPF-100", severity="warning",
            message=f"load_upf references '{loaded}' which is not among the "
                    f"validated input files - hierarchy is unresolved{suffix}.",
            line=events[0].get("line"),
            evidence=[f"load_upf scope: {s}" for s in scopes]))
    return findings


# ---------------------------------------------------------------------------
# Strategy interactions (UPF-085/086) and wildcard specificity (UPF-087)
# ---------------------------------------------------------------------------

@_register("UPF-085")
def _duplicate_strategy(model: PowerIntentModel):
    from ..analysis.strategy_interactions import analyze_strategy_interactions

    return [i.finding for i in analyze_strategy_interactions(model).interactions
            if i.code == "UPF-085" and i.finding is not None]


@_register("UPF-086")
def _strategy_conflict(model: PowerIntentModel):
    from ..analysis.strategy_interactions import analyze_strategy_interactions

    return [i.finding for i in analyze_strategy_interactions(model).interactions
            if i.code == "UPF-086" and i.finding is not None]


@_register("UPF-087")
def _wildcard_specificity(model: PowerIntentModel):
    from ..analysis.wildcard_analyzer import analyze_wildcards

    return [
        Finding(
            rule="UPF-087",
            severity="warning" if a.risk_level == "HIGH" else "info",
            message=f"low-specificity wildcard '{a.pattern}' used for "
                    f"{a.context} (specificity {a.specificity:.2f}, risk "
                    f"{a.risk_score}/10 {a.risk_level}) - matches resolve at "
                    f"elaboration time and may drift.",
        )
        for a in analyze_wildcards(model).assessments
        if a.risk_level != "LOW"
    ]


def build_rule_handlers():
    """Return the handler table (kept for API symmetry with sdc-tools)."""
    return RULE_HANDLERS


__all__ = ["RULE_HANDLERS", "build_rule_handlers"]