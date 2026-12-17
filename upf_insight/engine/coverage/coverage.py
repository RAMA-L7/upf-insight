"""Power-intent coverage analysis.

Mirrors the sdc-tools `coverage` module: answers "is every power domain /
supply / strategy family accounted for?".

Coverage is *structural* evidence, distinct from rule findings:

- domain coverage: every domain has a primary supply and (where switchable)
  the expected strategy families - but only *proven* gaps lower the ratio;
- supply coverage: every declared supply is referenced by at least one domain
  or PST;
- strategy coverage: retention domains have retention, etc.

Proven vs. unverified gaps
--------------------------
A structural expectation that is not met is only a PROVEN gap when the model
carries evidence that the expectation applies:

- ``switchable but no level-shifter strategy`` is proven when a signal
  crossing between two different domains is known (from the netlist design
  context) or when two interacting domains declare different supply voltages,
  and the switchable domain declares no level-shifter strategy;
- otherwise the same missing strategy is UNVERIFIED: without a netlist or a
  voltage difference the tool cannot know whether any signal crosses that
  boundary, so it is reported as ``"unverified - no crossing evidence"``
  (advisory/info) and never lowers the ratio.

Domain-coverage ratio (explicit definition)::

    domain_coverage = |{d : d has no PROVEN gap}| / |{d}|

Every domain counts once in the denominator; a domain counts in the numerator
only when it carries no proven gap. Unverified items enter neither side.
``covered`` on a domain means exactly "no proven gap".

Domain types in the breakdown are structural:

- ``switchable`` - a power switch drives the domain's primary supply;
- ``always_on``  - not switchable and has a primary supply;
- ``unknown``    - no primary supply declared.

``always_on`` here is the structural complement of switchable (coverage-grade
evidence), not the rule-grade ALWAYS_ON verdict of
:func:`upf_insight.model.relations.derive_domain_relations`.

No coverage claim implies correctness - it reports what the intent *touches*.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Dict, List, Optional

from ...model.power_model import PowerIntentModel

DIM_COVERAGE = "COVERAGE"

#: Domain types used by the structural breakdown.
DOMAIN_ALWAYS_ON = "always_on"
DOMAIN_SWITCHABLE = "switchable"
DOMAIN_UNKNOWN = "unknown"
_DOMAIN_TYPES = (DOMAIN_ALWAYS_ON, DOMAIN_SWITCHABLE, DOMAIN_UNKNOWN)

#: Human-readable proven gap messages (``gaps`` keeps its historical text).
GAP_NO_PRIMARY_SUPPLY = "no primary supply"
GAP_NO_ISOLATION = "switchable but no isolation strategy"
GAP_NO_LEVEL_SHIFTER = "switchable but no level-shifter strategy"

#: Advisory message for a missing strategy the design cannot prove is needed.
UNVERIFIED_LS_NO_CROSSING = "unverified - no crossing evidence"

#: Stable machine codes for the gap-kind breakdown.
KIND_NO_PRIMARY_SUPPLY = "no_primary_supply"
KIND_NO_ISOLATION = "isolation_missing"
KIND_LS_CROSSING = "level_shifter_crossing"
KIND_LS_VOLTAGE = "level_shifter_voltage"
KIND_LS_NO_CROSSING = "level_shifter_no_crossing_evidence"

_PROVEN_KINDS = (KIND_NO_PRIMARY_SUPPLY, KIND_NO_ISOLATION,
                 KIND_LS_CROSSING, KIND_LS_VOLTAGE)
_UNVERIFIED_KINDS = (KIND_LS_NO_CROSSING,)

#: Machine-readable statement of the ratio, mirrored into the JSON output.
DOMAIN_COVERAGE_DEFINITION = (
    "covered_domains / domains; a domain is covered when it has no PROVEN "
    "gap (known signal crossing or differing declared voltages without a "
    "level-shifter strategy, missing primary supply, missing isolation); "
    "unverified items never lower the ratio"
)

_ELEMENT_INDEX_RE = re.compile(r"\[[^\]]*\]")


@dataclass
class DomainCoverage:
    domain: str
    has_primary_supply: bool = False
    is_switchable: bool = False
    has_isolation: bool = False
    has_retention: bool = False
    has_level_shifter: bool = False
    has_repeater: bool = False
    covered: bool = False
    gaps: List[str] = field(default_factory=list)
    unverified: List[str] = field(default_factory=list)
    domain_type: str = DOMAIN_UNKNOWN
    gap_kinds: List[str] = field(default_factory=list)
    unverified_kinds: List[str] = field(default_factory=list)
    declared_voltage: Optional[float] = None
    crossings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "domain": self.domain,
            "has_primary_supply": self.has_primary_supply,
            "is_switchable": self.is_switchable,
            "has_isolation": self.has_isolation,
            "has_retention": self.has_retention,
            "has_level_shifter": self.has_level_shifter,
            "has_repeater": self.has_repeater,
            "covered": self.covered,
            "gaps": self.gaps,
            "unverified": self.unverified,
            "domain_type": self.domain_type,
            "gap_kinds": self.gap_kinds,
            "unverified_kinds": self.unverified_kinds,
        }
        if self.declared_voltage is not None:
            d["declared_voltage"] = self.declared_voltage
        if self.crossings:
            d["crossings"] = self.crossings
        return d


@dataclass
class CoverageResult:
    domains: List[DomainCoverage] = field(default_factory=list)
    referenced_supplies: List[str] = field(default_factory=list)
    declared_supplies: List[str] = field(default_factory=list)
    unreferenced_supplies: List[str] = field(default_factory=list)
    domain_coverage: float = 0.0
    supply_coverage: float = 0.0
    domain_coverage_definition: str = DOMAIN_COVERAGE_DEFINITION
    domain_type_breakdown: Dict[str, Dict[str, int]] = field(default_factory=dict)
    gap_kind_breakdown: Dict[str, Dict[str, int]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "domains": [d.to_dict() for d in self.domains],
            "referenced_supplies": self.referenced_supplies,
            "declared_supplies": self.declared_supplies,
            "unreferenced_supplies": self.unreferenced_supplies,
            "domain_coverage": self.domain_coverage,
            "supply_coverage": self.supply_coverage,
            "domain_coverage_definition": self.domain_coverage_definition,
            "domain_type_breakdown": {
                k: dict(sorted(v.items()))
                for k, v in sorted(self.domain_type_breakdown.items())
            },
            "gap_kind_breakdown": {
                k: dict(sorted(v.items()))
                for k, v in sorted(self.gap_kind_breakdown.items())
            },
        }


def _switchable_outputs(model: PowerIntentModel) -> set:
    return {sw.output_supply for sw in model.switches.values() if sw.output_supply}


def _domain_primary_power(model: PowerIntentModel, dom) -> Optional[str]:
    if "primary_power_net" in dom.primary_supply_sets:
        return dom.primary_supply_sets["primary_power_net"]
    if "primary" in dom.primary_supply_sets:
        return dom.primary_supply_sets["primary"]
    for key, val in dom.primary_supply_sets.items():
        if key.lower() == "power":
            return val
    return None


def _collect_supplies(model: PowerIntentModel) -> set:
    names = set()
    for table in (model.supply_nets, model.supply_sets, model.supply_ports):
        for obj in table.values():
            names.add(obj.name)
    return names


def _referenced_supplies(model: PowerIntentModel) -> set:
    refs = set()
    for dom in model.domains.values():
        primary = _domain_primary_power(model, dom)
        if primary:
            refs.add(primary)
    for ss in model.supply_sets.values():
        for func in ss.functions.values():
            refs.add(func.strip("{}"))
    for pst in model.psts.values():
        for st in pst.states:
            refs.update(st.supply_states.keys())
    for iso in model.isolation:
        if iso.isolation_supply:
            refs.add(iso.isolation_supply)
    for ret in model.retentions:
        if ret.retention_supply:
            refs.add(ret.retention_supply)
    for rep in model.repeaters:
        if rep.repeater_supply:
            refs.add(rep.repeater_supply)
    for sw in model.switches.values():
        if sw.input_supply:
            refs.add(sw.input_supply)
        if sw.output_supply:
            refs.add(sw.output_supply)
    for eq in model.equivalences:
        refs.update(eq["names"])
    return refs


# ---------------------------------------------------------------------------
# Evidence helpers: declared voltages, domain interactions, netlist crossings
# ---------------------------------------------------------------------------

def _supply_voltages(model: PowerIntentModel) -> Dict[str, float]:
    """Declared voltage per supply (max numeric state, e.g. ON over OFF).

    ``add_port_state`` / ``add_supply_state`` record states per supply; a
    supply's operating voltage is the highest numeric state declared for it
    (OFF states are typically numeric-less, and an OFF 0.0 must not mask the
    powered level).
    """
    volts: Dict[str, float] = {}
    for st in model.supply_states:
        if st.voltage is None:
            continue
        parent = (st.parent or "").strip()
        if not parent:
            continue
        prev = volts.get(parent)
        volts[parent] = st.voltage if prev is None else max(prev, st.voltage)
    return volts


def _declared_voltage(volts: Dict[str, float], name: Optional[str]) -> Optional[float]:
    """Voltage for a supply reference, resolving scope-qualified spellings.

    Exact name first; otherwise a unique voltage across suffix matches (a
    state declared as ``SW/vout`` matches the scoped ``top/SW/vout``). An
    ambiguous match with conflicting voltages returns None rather than
    guessing.
    """
    if not name:
        return None
    n = name.strip().strip("/")
    if not n:
        return None
    if n in volts:
        return volts[n]
    matches = {v for k, v in volts.items()
               if k == n or k.endswith("/" + n) or n.endswith("/" + k)}
    return matches.pop() if len(matches) == 1 else None


def _switch_for_supply(model: PowerIntentModel, supply: Optional[str]):
    """The switch driving *supply*, deterministic when several do."""
    if not supply:
        return None
    exact = [sw for sw in model.switches.values() if sw.output_supply == supply]
    if not exact:
        exact = [sw for sw in model.switches.values()
                 if sw.output_supply and (
                     sw.output_supply.endswith("/" + supply)
                     or supply.endswith("/" + sw.output_supply))]
    return sorted(exact, key=lambda sw: sw.name)[0] if exact else None


def _domain_voltage(model: PowerIntentModel, dom,
                    volts: Dict[str, float]) -> Optional[float]:
    """Declared voltage of a domain's primary supply.

    Falls back from the primary net to the switch output port path, then the
    switch's input supply: a power switch does not change the voltage level,
    so an input state is valid evidence when the output declares none.
    """
    primary = _domain_primary_power(model, dom)
    candidates: List[Optional[str]] = [primary]
    # A supply-set reference names the set, not the rail: expand it for the
    # voltage lookup only (the coverage/back-compat paths keep the raw name).
    if primary:
        ss = (model.supply_sets.get(model.scope_key(primary, dom.scope))
              or model.supply_sets.get(primary))
        if ss is not None:
            candidates.append(ss.functions.get("power"))
            candidates.append(ss.functions.get("primary_power_net"))
    sw = _switch_for_supply(model, primary)
    if sw is None:
        for cand in candidates:
            sw = _switch_for_supply(model, cand)
            if sw is not None:
                break
    if sw is not None:
        if sw.output_port_role:
            candidates.append(f"{sw.name}/{sw.output_port_role}")
        candidates.append(sw.output_supply)
        candidates.append(sw.input_supply)
    for cand in candidates:
        v = _declared_voltage(volts, cand)
        if v is not None:
            return v
    return None


def _normalize_path(name: str) -> str:
    """Structural element/endpoint path: dots to slashes, indices dropped."""
    text = (name or "").strip().strip("/").replace(".", "/")
    parts: List[str] = []
    for segment in text.split("/"):
        segment = _ELEMENT_INDEX_RE.sub("", segment).strip()
        if segment:
            parts.append(segment)
    return "/".join(parts)


def _paths_related(a: str, b: str) -> bool:
    """True when two normalized paths name the same or a nested object."""
    if not a or not b:
        return False
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def _domain_interactions(
    model: PowerIntentModel,
    domains: list,
    domain_power: Dict[str, Optional[str]],
) -> Dict[str, List[str]]:
    """Domain pairs the power intent structurally ties together.

    Interaction evidence is deliberately conservative (it only backs the
    voltage-difference proof): a switch linking an input supply to an output
    supply owned by two domains, or hierarchical containment of one domain's
    elements in another's. Merely sharing a ground net is not an interaction.
    """
    pairs = set()
    owners: Dict[str, set] = {}
    for dom in domains:
        power = domain_power.get(dom.name)
        if power:
            owners.setdefault(power, set()).add(dom.name)

    def owners_of(supply: Optional[str]) -> set:
        if not supply:
            return set()
        found = set(owners.get(supply, ()))
        if not found:
            for name, names in owners.items():
                if _paths_related(name, supply):
                    found |= names
        return found

    for sw in model.switches.values():
        for a in sorted(owners_of(sw.input_supply)):
            for b in sorted(owners_of(sw.output_supply)):
                if a != b:
                    pairs.add(tuple(sorted((a, b))))

    normalized = {
        d.name: [n for n in (_normalize_path(e) for e in d.elements) if n]
        for d in domains
    }
    names = sorted(normalized)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if any(_paths_related(x, y)
                   for x in normalized[a] for y in normalized[b]):
                pairs.add((a, b))

    partners: Dict[str, List[str]] = {}
    for a, b in sorted(pairs):
        partners.setdefault(a, []).append(b)
        partners.setdefault(b, []).append(a)
    return {name: sorted(set(others)) for name, others in partners.items()}


def _domain_crossings(model: PowerIntentModel, domains: list) -> Dict[str, List[str]]:
    """Known signal crossings between domains, from the netlist context.

    A crossing is a signal whose driver resolves to one domain and a receiver
    to a different one. Without a design context there is no crossing
    evidence and the map is empty. Element matching is structural (suffix
    aware, indices normalized), mirroring :class:`DesignContext`.
    """
    context = getattr(model, "design", None)
    if context is None or not hasattr(context, "signals"):
        return {}
    elements = {
        d.name: [n for n in (_normalize_path(e) for e in d.elements) if n]
        for d in domains
    }

    def domains_at(endpoint: Optional[str], scope: str) -> set:
        if not endpoint:
            return set()
        candidates = {_normalize_path(endpoint)}
        if scope:
            candidates.add(_normalize_path(scope + "/" + endpoint))
        found = set()
        for name in sorted(elements):
            for element in elements[name]:
                if any(_paths_related(candidate, element)
                       for candidate in candidates):
                    found.add(name)
                    break
        return found

    crossings: Dict[str, set] = {}

    def record(conn, scope: str) -> None:
        if not isinstance(conn, dict):
            return
        drivers = domains_at(conn.get("driver"), scope)
        for receiver in conn.get("receivers") or []:
            for a in sorted(drivers):
                for b in sorted(domains_at(receiver, scope)):
                    if a != b:
                        crossings.setdefault(a, set()).add(b)
                        crossings.setdefault(b, set()).add(a)

    for signal in sorted(context.signals or {}):
        record(context.signals[signal], "")
    for scope in sorted(context.scoped_signals or {}):
        for signal in sorted(context.scoped_signals[scope] or {}):
            record(context.scoped_signals[scope][signal], scope)
    return {name: sorted(others) for name, others in crossings.items()}


def analyze_coverage(model: PowerIntentModel) -> CoverageResult:
    """Compute structural power-intent coverage for a model."""
    result = CoverageResult()
    switched = _switchable_outputs(model)

    iso_domains = {iso.domain for iso in model.isolation}
    ret_domains = {ret.domain for ret in model.retentions}
    ls_domains = {ls.domain for ls in model.level_shifters}
    rep_domains = {rep.domain for rep in model.repeaters}

    domains = list(model.domains.values())
    domain_power = {dom.name: _domain_primary_power(model, dom)
                    for dom in domains}
    volts = _supply_voltages(model)
    domain_volts = {dom.name: _domain_voltage(model, dom, volts)
                    for dom in domains}
    interactions = _domain_interactions(model, domains, domain_power)
    crossings = _domain_crossings(model, domains)

    for key, dom in model.domains.items():
        primary = domain_power[dom.name]
        dc = DomainCoverage(domain=dom.name,
                            has_primary_supply=primary is not None,
                            is_switchable=primary in switched)
        dc.has_isolation = dom.name in iso_domains
        dc.has_retention = dom.name in ret_domains
        dc.has_level_shifter = dom.name in ls_domains
        dc.has_repeater = dom.name in rep_domains
        dc.declared_voltage = domain_volts[dom.name]
        dc.crossings = crossings.get(dom.name, [])
        if dc.is_switchable:
            dc.domain_type = DOMAIN_SWITCHABLE
        elif dc.has_primary_supply:
            dc.domain_type = DOMAIN_ALWAYS_ON
        else:
            dc.domain_type = DOMAIN_UNKNOWN

        if not dc.has_primary_supply:
            dc.gaps.append(GAP_NO_PRIMARY_SUPPLY)
            dc.gap_kinds.append(KIND_NO_PRIMARY_SUPPLY)
        if dc.is_switchable and not dc.has_isolation:
            dc.gaps.append(GAP_NO_ISOLATION)
            dc.gap_kinds.append(KIND_NO_ISOLATION)
        if dc.is_switchable and not dc.has_level_shifter:
            voltage_partners = [
                other for other in interactions.get(dom.name, [])
                if dc.declared_voltage is not None
                and domain_volts.get(other) is not None
                and domain_volts[other] != dc.declared_voltage
            ]
            if dc.crossings:
                dc.gaps.append(GAP_NO_LEVEL_SHIFTER)
                dc.gap_kinds.append(KIND_LS_CROSSING)
            elif voltage_partners:
                dc.gaps.append(GAP_NO_LEVEL_SHIFTER)
                dc.gap_kinds.append(KIND_LS_VOLTAGE)
            else:
                dc.unverified.append(UNVERIFIED_LS_NO_CROSSING)
                dc.unverified_kinds.append(KIND_LS_NO_CROSSING)
        dc.gap_kinds = sorted(set(dc.gap_kinds))
        dc.unverified_kinds = sorted(set(dc.unverified_kinds))
        dc.covered = not dc.gaps
        result.domains.append(dc)

    declared = _collect_supplies(model)
    referenced = _referenced_supplies(model)
    result.declared_supplies = sorted(declared)
    result.referenced_supplies = sorted(referenced & declared)
    result.unreferenced_supplies = sorted(declared - referenced)

    type_breakdown = {
        domain_type: {"domains": 0, "covered": 0,
                      "with_proven_gaps": 0, "with_unverified": 0}
        for domain_type in _DOMAIN_TYPES
    }
    kind_breakdown: Dict[str, Dict[str, int]] = {
        "proven": {kind: 0 for kind in _PROVEN_KINDS},
        "unverified": {kind: 0 for kind in _UNVERIFIED_KINDS},
    }
    for dc in result.domains:
        entry = type_breakdown[dc.domain_type]
        entry["domains"] += 1
        if dc.covered:
            entry["covered"] += 1
        if dc.gaps:
            entry["with_proven_gaps"] += 1
        if dc.unverified:
            entry["with_unverified"] += 1
        for kind in dc.gap_kinds:
            kind_breakdown["proven"][kind] += 1
        for kind in dc.unverified_kinds:
            kind_breakdown["unverified"][kind] += 1
    result.domain_type_breakdown = type_breakdown
    result.gap_kind_breakdown = kind_breakdown

    # domain_coverage counts only PROVEN gaps (see module docstring):
    # covered domains / all domains; unverified items never lower it.
    if result.domains:
        result.domain_coverage = round(
            sum(1 for d in result.domains if d.covered) / len(result.domains), 2)
    if declared:
        result.supply_coverage = round(len(referenced & declared) / len(declared), 2)
    return result


__all__ = ["DomainCoverage", "CoverageResult", "analyze_coverage"]
