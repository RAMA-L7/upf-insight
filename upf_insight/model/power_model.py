"""Power-intent model - the in-memory object graph built from UPF commands.

UPF is hierarchical and stateful, so validation runs against a model rather
than against raw text. This module defines the core entities:

- Scope (hierarchy position)
- Power domains (with their element sets)
- Supply ports / nets / sets (and their functions and connectivity)
- Power switches (control + supply mapping)
- Power states, supply states, and the Power State Table (PST)
- Strategies: isolation, level shifting, retention (with control/clamp/location)

Entities are deliberately plain data objects; rules live in the checker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Scope spelling
# ---------------------------------------------------------------------------
# IEEE 1801 scope names are hierarchical paths: ``/a/b`` (absolute from the
# design top) and ``a/b`` (the same path written relative to the top) name the
# SAME scope. The model historically stored the spelling as written, so a
# supply declared under ``set_scope /a`` was keyed ``/a/VDD`` while a reference
# written ``a/VDD`` never matched it. These helpers are the single
# normalization every lookup uses; stored keys keep their original spelling so
# existing model output is unchanged, and lookups try both spellings
# symmetrically instead of special-casing any one rule.


def scope_norm(scope: Optional[str]) -> str:
    """Normalized scope path: no leading/trailing ``/``, ``""`` for the top."""
    s = (scope or "").strip().strip("/")
    return "" if s in ("", ".") else s


def scope_spellings(scope: Optional[str]) -> List[str]:
    """Both spellings a scope may have in a stored key: ``a/b`` and ``/a/b``."""
    s = scope_norm(scope)
    if not s:
        return [""]
    return [s, f"/{s}"]


def resolve_scoped_key(table: dict, name: Optional[str], scope: Optional[str],
                       bare_fallback: bool = False) -> Optional[str]:
    """Resolve a UPF object reference to a key in ``table``.

    Resolution mirrors IEEE 1801 scoping: an exact key first (as written, so
    an already-qualified path wins), then the name read relative to the
    current scope walking child -> parent -> top. Both scope spellings are
    tried at every level, so ``/a/b`` and ``a/b`` reach the same declaration
    regardless of how the key was stored. A path-like name that still misses
    is matched against a *unique* key suffix. ``bare_fallback`` also accepts a
    unique bare name; it is used for domain references, whose key is the
    domain's own name even when the reference is an instance-qualified path
    (``INST_LOOP[0].ram_instance/PD_PART0`` -> ``PD_PART0``).

    Ambiguity returns ``None``: a scope is never invented. Every candidate
    list is sorted, so the result cannot depend on dict hash order.
    """
    if not name:
        return None
    n = name.strip()
    if not n or n in (".", ".."):
        return None
    path = "/" in n.strip("/")
    rel = n.lstrip("/")
    if path:
        for cand in (n, rel, "/" + rel):
            if cand in table:
                return cand
    cur = scope_norm(scope)
    while cur:
        for prefix in scope_spellings(cur):
            cand = f"{prefix}/{rel}"
            if cand in table:
                return cand
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
    if n in table:
        return n
    if path:
        matches = sorted(k for k in table if k.endswith("/" + rel))
        if len(matches) == 1:
            return matches[0]
    if bare_fallback:
        bare = rel.rsplit("/", 1)[-1]
        matches = sorted(k for k in table if k.rsplit("/", 1)[-1] == bare)
        if len(matches) == 1:
            return matches[0]
    return None


@dataclass
class PowerDomain:
    name: str
    scope: str
    elements: List[str] = field(default_factory=list)
    primary_supply_sets: Dict[str, str] = field(default_factory=dict)
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    exclude_elements: List[str] = field(default_factory=list)
    #: ``create_power_domain -include_scope``: the domain covers the whole
    #: current scope (no explicit element list is needed).
    include_scope: bool = False
    #: ``create_power_domain -atomic``: no nested power domains inside it.
    atomic: bool = False
    #: ``create_power_domain -scope <s>``: scope the domain's elements live
    #: in, when it differs from the scope the command was issued in.
    element_scope: Optional[str] = None


@dataclass
class SupplyPort:
    name: str
    scope: str
    direction: str = "inout"  # in | out | inout
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    domain: Optional[str] = None


@dataclass
class SupplyNet:
    name: str
    scope: str
    connected_to: List[str] = field(default_factory=list)  # resolve_net identifiers
    #: Scoped identity of each ``connected_to`` entry, index-parallel: the
    #: key the target resolved to, or the raw target when it resolved to
    #: nothing. ``connected_to`` keeps the historical bare-name view consumed
    #: by the flat rules; this list keeps the scope, so hierarchical reasoning
    #: (domain typing, switch ownership) can tell ``a/VDD`` from ``b/VDD``
    #: instead of collapsing every same-named port into one string.
    connected_keys: List[str] = field(default_factory=list)
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    resolve: Optional[str] = None
    domain: Optional[str] = None
    #: ``create_supply_net -direction``: in | out | inout, when declared.
    direction: Optional[str] = None
    #: ``create_supply_net -reuse``: an existing net of this name is reused
    #: rather than redefined (the builder keeps the existing object).
    reuse: bool = False
    #: ``create_supply_net -exclude``: the net is excluded from the scope's
    #: implicit supply set. Retained verbatim; no rule consumes it yet.
    exclude: bool = False
    #: ``connect_supply_net -resolve``: resolution function for this
    #: connection (distinct from the net's own ``resolve``).
    connect_resolve: Optional[str] = None


@dataclass
class SupplySet:
    name: str
    scope: str
    functions: Dict[str, str] = field(default_factory=dict)  # power/ground -> supply
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None


@dataclass
class PowerSwitch:
    name: str
    scope: str
    input_supply: Optional[str] = None
    output_supply: Optional[str] = None
    control_port: Optional[str] = None
    #: Role half of a ``-control_port {role signal}`` pair (e.g. ``ctrl``).
    #: Retained because on/off-state conditions may legitimately reference the
    #: role rather than the signal: ``-on_state {on_s vin {ctrl}}``.
    control_port_role: Optional[str] = None
    #: Role halves of the supply-port pairs, e.g. ``{vout VDD_SW}`` yields
    #: ``("vout", "vin")``. IEEE 1801 lets ``create_pst -supplies`` name a
    #: switched supply by its *port path* (``SW/vout``) as well as by its net
    #: name, so the role is needed to recognise a supply the PST does model.
    output_port_role: Optional[str] = None
    input_port_role: Optional[str] = None
    on_state: Optional[str] = None      # on-state name (from -on_state triple)
    off_state: Optional[str] = None     # off-state name (from -off_state triple)
    on_state_supply: Optional[str] = None       # supply port in the on-state triple
    on_state_condition: List[str] = field(default_factory=list)
    off_state_condition: List[str] = field(default_factory=list)
    #: ``create_power_switch -domain``: domain the switch belongs to.
    domain: Optional[str] = None
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None


@dataclass
class SupplyState:
    """A legal state of one supply (net/set), e.g. ON / OFF / VDD_0_9."""

    name: str
    parent: str
    type: str = "supply_state"  # supply_state | port_state
    voltage: Optional[float] = None  # nominal voltage in volts, if declared
    declared_line: Optional[int] = None


@dataclass
class PowerState:
    """One row of a Power State Table."""

    name: str
    supply_states: Dict[str, str] = field(default_factory=dict)
    is_directed: bool = False
    #: ``add_pst_state -complete``: the row is a complete state assignment.
    is_complete: bool = False
    declared_line: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "supply_states": self.supply_states,
            "is_directed": self.is_directed,
            "is_complete": self.is_complete,
            "declared_line": self.declared_line,
        }


@dataclass
class Pst:
    name: str
    scope: str
    states: List[PowerState] = field(default_factory=list)
    transitions: List[tuple] = field(default_factory=list)  # (src, dst)
    declared_line: Optional[int] = None
    #: Supply names from ``create_pst -supplies``, in declaration order.
    #: IEEE 1801 maps ``add_pst_state -state`` entries *positionally* onto this
    #: list, so it must be retained — without it the positional form is
    #: unresolvable and every state reads as unreferenced.
    supply_list: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "scope": self.scope,
            "states": [s.to_dict() for s in self.states],
            "transitions": [list(t) for t in self.transitions],
            "declared_line": self.declared_line,
            "supply_list": list(self.supply_list),
        }


@dataclass
class IsolationStrategy:
    domain: str
    elements: List[str] = field(default_factory=list)
    clamp_value: Optional[str] = None
    location: str = "self"  # self | parent | fanout
    isolation_supply: Optional[str] = None
    #: ``set_isolation -isolation_ground_net`` / ``-isolation_supply_set``:
    #: the other supply references a strategy may name besides the power net.
    isolation_ground_net: Optional[str] = None
    isolation_supply_set: Optional[str] = None
    control_signal: Optional[str] = None
    control_sense: Optional[str] = None        # from set_isolation_control -isolation_sense
    control_condition: Optional[str] = None    # from set_isolation_control -isolation_condition
    #: ``set_isolation_control -isolation_power_net / -isolation_ground_net /
    #: -location``: the control cell's supply references and placement.
    control_power_net: Optional[str] = None
    control_ground_net: Optional[str] = None
    control_location: Optional[str] = None
    applies_to: str = "outputs"  # outputs | inputs | internal | inout | outputs,inputs
    #: ``set_isolation`` modifiers retained verbatim on the strategy.
    no_isolation: bool = False
    source: bool = False
    sink: bool = False
    diff_supply_only: bool = False
    force_isolation: bool = False
    use_equivalence: bool = False
    #: ``set_isolation -name``: instance name of the isolation strategy.
    name: Optional[str] = None
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    scope: str = "."
    exclude_elements: List[str] = field(default_factory=list)


@dataclass
class LevelShifterStrategy:
    domain: str
    elements: List[str] = field(default_factory=list)
    location: str = "self"  # self | parent | fanout
    threshold: Optional[float] = None
    rule: str = "low_to_high"  # low_to_high | high_to_low | both
    applies_to: str = ""      # inputs | outputs | internal | inout (empty = unspecified)
    control_signal: Optional[str] = None  # from set_level_shifter_control
    control_location: Optional[str] = None  # from set_level_shifter_control -location
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    scope: str = "."
    exclude_elements: List[str] = field(default_factory=list)


@dataclass
class RetentionStrategy:
    domain: str
    elements: List[str] = field(default_factory=list)
    retention_supply: Optional[str] = None
    #: ``set_retention -retention_ground_net``: ground reference for the
    #: retention supply, kept beside the power net.
    retention_ground_net: Optional[str] = None
    save_signal: Optional[str] = None
    restore_signal: Optional[str] = None
    #: Signal halves of ``-save_signal {sig sense}`` / ``-restore_signal``, with
    #: the polarity split off. ``save_signal`` keeps the raw token for
    #: provenance; these carry the bare signal so design-aware rules can
    #: resolve it against real design objects instead of comparing against the
    #: literal string ``'{save high}'``.
    save_signal_name: Optional[str] = None
    save_signal_sense: Optional[str] = None
    restore_signal_name: Optional[str] = None
    restore_signal_sense: Optional[str] = None
    control_signal: Optional[str] = None  # from set_retention_control -retention_signal
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    scope: str = "."
    exclude_elements: List[str] = field(default_factory=list)


@dataclass
class RepeaterStrategy:
    """A signal repeater inserted on a domain boundary (IEEE 1801 set_repeater).

    Repeaters are the buffering counterpart of isolation: they re-drive signals
    crossing a domain boundary while the source domain is powered down or for
    fanout, using an independent repeater supply and an enable signal.
    """

    domain: str
    elements: List[str] = field(default_factory=list)
    repeater_supply: Optional[str] = None
    location: str = "self"  # self | parent | fanout
    driver_type: str = ""   # minimal | non_inverting | inverting
    sense: Optional[str] = None
    inverted: bool = False
    signal: Optional[str] = None        # -repeater_signal
    isolation_supply: Optional[str] = None  # -repeater_isolation_supply
    control_signal: Optional[str] = None    # from set_repeater_control
    control_location: Optional[str] = None  # from set_repeater_control -location
    declared_line: Optional[int] = None
    declared_file: Optional[str] = None
    scope: str = "."


@dataclass
class PowerIntentModel:
    """Aggregate power-intent model for one design scope."""

    upf_version: Optional[str] = None
    design_top: Optional[str] = None
    current_scope: str = "."
    domains: Dict[str, PowerDomain] = field(default_factory=dict)
    supply_ports: Dict[str, SupplyPort] = field(default_factory=dict)
    supply_nets: Dict[str, SupplyNet] = field(default_factory=dict)
    supply_sets: Dict[str, SupplySet] = field(default_factory=dict)
    switches: Dict[str, PowerSwitch] = field(default_factory=dict)
    supply_states: List[SupplyState] = field(default_factory=list)
    #: Power State Tables keyed by scoped identity
    #: (``scope_key(pst.name, pst.scope)``): ``PST`` at the top scope,
    #: ``sub/PST`` in ``sub``. A bare name is only a key in the flat scope,
    #: so same-named tables in different scopes are distinct objects.
    psts: Dict[str, Pst] = field(default_factory=dict)
    isolation: List[IsolationStrategy] = field(default_factory=list)
    level_shifters: List[LevelShifterStrategy] = field(default_factory=list)
    retentions: List[RetentionStrategy] = field(default_factory=list)
    repeaters: List[RepeaterStrategy] = field(default_factory=list)
    port_attributes: Dict[str, List[str]] = field(default_factory=dict)
    port_attribute_records: List[dict] = field(default_factory=list)
    #: strategy->control bindings collected from set_*_control commands
    isolation_controls: Dict[str, dict] = field(default_factory=dict)
    retention_controls: Dict[str, dict] = field(default_factory=dict)
    level_shifter_controls: Dict[str, dict] = field(default_factory=dict)
    repeater_controls: Dict[str, dict] = field(default_factory=dict)
    #: supply maps declared by load_upf -supply (local supply -> parent supply)
    supply_maps: List[dict] = field(default_factory=list)
    #: hierarchical UPF events (promote/demote) and nested loads
    hierarchy_events: List[dict] = field(default_factory=list)
    load_upf_events: List[dict] = field(default_factory=list)
    #: supply equivalence pairs (set_equivalent) and library cell mappings
    equivalences: List[dict] = field(default_factory=list)
    library_mappings: List[dict] = field(default_factory=list)
    commands_seen: int = 0
    #: provenance index: source file -> sorted, de-duplicated line numbers of
    #: the commands it declared. Built from the authoritative CommandRecord
    #: stream so findings can carry file provenance without each model object
    #: retaining it. The file is the key because line numbers repeat across
    #: files: a line-only index cannot say *which* file a command came from.
    record_locations: Dict[str, List[int]] = field(default_factory=dict)
    #: Every command record keyed by ``"<file>::<line>"`` -> verbatim text.
    #: Line numbers repeat across files, so a global line index cannot say
    #: *which* file a finding came from. This map can, and is what finding
    #: provenance is resolved from (see ``resolve_provenance``).
    record_texts: Dict[str, str] = field(default_factory=dict)
    #: basenames of every validated input file (for load_upf resolution)
    record_file_names: set = field(default_factory=set)
    unsupported_commands: List[str] = field(default_factory=list)
    #: Accepted-but-unmodeled options actually used:
    #: ``{command, option, line, file}`` per occurrence (see option_contract).
    unmodeled_options: List[dict] = field(default_factory=list)
    # --- Syntax & reference layer bookkeeping (populated by the builder) ---
    syntax_issues: List[dict] = field(default_factory=list)      # {rule, message, line, support}
    duplicate_definitions: List[dict] = field(default_factory=list)  # {name, kind, old_line, new_line}
    definitions: Dict[str, dict] = field(default_factory=dict)   # scoped key -> {kind, line}
    references: List[dict] = field(default_factory=list)         # {kind, name, key, line}
    scope_changes: List[dict] = field(default_factory=list)      # {scope, line, file}
    design: Optional[object] = None  # DesignContext (netlist snapshot), if supplied

    def scope_key(self, name: str, scope: Optional[str] = None) -> str:
        """Fully-qualified identifier: ``<scope>/<name>``.

        The scope is stored as written (an absolute ``/a/b`` keeps its leading
        ``/``). That spelling is not canonical: ``a/b`` names the same scope.
        Lookups therefore go through :func:`resolve_scoped_key`, which tries
        both spellings, rather than comparing keys as raw strings.
        """
        s = (scope or self.current_scope).rstrip("/")
        if s in (".", ""):
            return name
        return f"{s}/{name}"

    def files_for_line(self, line: Optional[int]) -> List[str]:
        """Source files that declared a command on ``line``, sorted and unique.

        Line numbers repeat across files, so a caller must treat a result with
        more than one file as ambiguous and leave the provenance empty rather
        than picking one - an invented file is worse than no file.
        """
        if line is None:
            return []
        return sorted(
            file for file, lines in self.record_locations.items() if line in lines
        )

    @property
    def record_files(self) -> Dict[int, List[str]]:
        """``line -> files`` view derived from :attr:`record_locations`.

        Read-only compatibility view: ``record_locations`` is the single
        source of truth, and this is rebuilt on every access so it can never
        drift from it.
        """
        index: Dict[int, List[str]] = {}
        for file in sorted(self.record_locations):
            for line in self.record_locations[file]:
                index.setdefault(line, []).append(file)
        return index

    def to_dict(self) -> dict:
        """Serialize the model for `upf-insight model` JSON output.

        ``psts`` is keyed by scoped identity: a flat design keeps the bare
        table name (``PST``), while a composed multi-scope design shows
        ``<scope>/<name>`` (``u_core/PST``) so same-named tables stay
        distinct. Every other collection is unchanged.
        """
        return {
            "upf_version": self.upf_version,
            "design_top": self.design_top,
            "current_scope": self.current_scope,
            "domains": {k: vars(v) for k, v in self.domains.items()},
            "supply_ports": {k: vars(v) for k, v in self.supply_ports.items()},
            "supply_nets": {k: vars(v) for k, v in self.supply_nets.items()},
            "supply_sets": {k: vars(v) for k, v in self.supply_sets.items()},
            "switches": {k: vars(v) for k, v in self.switches.items()},
            "supply_states": [vars(s) for s in self.supply_states],
            "psts": {k: v.to_dict() for k, v in self.psts.items()},
            "isolation": [vars(s) for s in self.isolation],
            "level_shifters": [vars(s) for s in self.level_shifters],
            "retentions": [vars(s) for s in self.retentions],
            "repeaters": [vars(s) for s in self.repeaters],
            "port_attributes": self.port_attributes,
            "port_attribute_records": self.port_attribute_records,
            "isolation_controls": self.isolation_controls,
            "retention_controls": self.retention_controls,
            "level_shifter_controls": self.level_shifter_controls,
            "repeater_controls": self.repeater_controls,
            "hierarchy_events": self.hierarchy_events,
            "load_upf_events": self.load_upf_events,
            "supply_maps": self.supply_maps,
            "equivalences": self.equivalences,
            "library_mappings": self.library_mappings,
            "commands_seen": self.commands_seen,
            "unsupported_commands": self.unsupported_commands,
            "unmodeled_options": self.unmodeled_options,
            "syntax_issues": self.syntax_issues,
            "duplicate_definitions": self.duplicate_definitions,
            "definitions": self.definitions,
            "references": self.references,
            "scope_changes": self.scope_changes,
            "design": self.design.to_dict() if (self.design is not None and hasattr(self.design, "to_dict")) else (self.design if self.design is not None else None),
        }


__all__ = [
    "PowerDomain",
    "SupplyPort",
    "SupplyNet",
    "SupplySet",
    "PowerSwitch",
    "SupplyState",
    "PowerState",
    "Pst",
    "IsolationStrategy",
    "LevelShifterStrategy",
    "RetentionStrategy",
    "RepeaterStrategy",
    "PowerIntentModel",
    "resolve_scoped_key",
    "scope_norm",
    "scope_spellings",
]