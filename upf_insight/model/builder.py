"""Power-intent model builder.

Walks preprocessed UPF command records and mutates a PowerIntentModel,
recording provenance (file:line) on every entity. Commands outside the
supported registry are captured in `unsupported_commands` so the trust /
support boundary can report exactly what was not modeled.
"""

from __future__ import annotations

import os
from bisect import insort
from typing import List, Optional

from ..preprocess.upf_preprocess import (
    CommandRecord,
    tcl_list_elements,
    tcl_raw_words,
)
from .option_contract import ACCEPTED_UNMODELED, option_status
from .power_model import (
    PowerIntentModel,
    PowerDomain,
    PowerSwitch,
    Pst,
    SupplyNet,
    SupplyPort,
    SupplySet,
    RepeaterStrategy,
)

# Subset of the UPF command grammar supported by the v1 model builder.
_SUPPORTED = {
    "upf_version",
    "set_design_top",
    "set_scope",
    "create_power_domain",
    "create_supply_net",
    "create_supply_port",
    "create_supply_set",
    "connect_supply_net",
    "create_power_switch",
    "add_port_state",
    "add_supply_state",
    "add_power_state",
    "create_pst",
    "add_pst_state",
    "add_state_transition",
    "set_isolation",
    "set_level_shifter",
    "set_retention",
    "set_repeater",
    "set_isolation_control",
    "set_retention_control",
    "set_level_shifter_control",
    "set_repeater_control",
    "load_upf",
    "set_domain_supply_net",
    "set_port_attributes",
    "set_equivalent",
    "update_supply_net",
    "update_supply_set",
    "map_isolation_cell",
    "map_level_shifter_cell",
    "map_retention_cell",
    "map_power_switch",
    "upf_promote",
    "upf_demote",
}

# Legal options per supported command (UPF 2.1/3.0 grammar). Used by UPF-002.
#
# Presence here means "legal UPF", not "fully modelled". Which options are
# actually read into the model is the separate contract in option_contract.py
# (MODELED vs ACCEPTED_UNMODELED); accepted-but-unmodeled options that a file
# actually uses are recorded on the model and surfaced as UNSUPPORTED by the
# support boundary instead of silently counting as VALIDATED.
_LEGAL_OPTIONS = {
    "create_power_domain": {"-elements", "-primary_supply_set", "-supply",
                            "-include_scope", "-scope", "-atomic",
                            "-exclude_elements", "-update"},
    "set_scope": set(),
    "load_upf": {"-scope", "-supply", "-update"},
    # -domain / -reuse / -exclude / -direction are defined by IEEE 1801 for
    # create_supply_net; -resolve takes a resolution function in UPF 3.x.
    "create_supply_net": {"-resolve", "-domain", "-reuse", "-exclude",
                          "-direction", "-update"},
    "create_supply_port": {"-direction", "-domain", "-update"},
    "create_supply_set": {"-function", "-power", "-ground", "-update"},
    "connect_supply_net": {"-ports", "-nets", "-resolve"},
    "create_power_switch": {"-domain", "-input_supply", "-output_supply",
                            "-input_supply_port", "-output_supply_port",
                            "-control_port", "-on_state", "-off_state", "-update"},
    "add_port_state": {"-state", "-update"},
    "add_supply_state": {"-state", "-update"},
    "add_power_state": {"-state", "-update"},
    "create_pst": {"-supplies", "-update"},
    "add_pst_state": {"-pst", "-state", "-is_directed", "-complete", "-update"},
    "add_state_transition": {"-state", "-next_state"},
    "set_isolation": {"-domain", "-elements", "-exclude_elements",
                      "-isolation_supply", "-isolation_power_net",
                      "-isolation_ground_net", "-isolation_supply_set",
                      "-clamp_value", "-location", "-applies_to",
                      "-isolation_signal", "-no_isolation", "-source", "-sink",
                      "-diff_supply_only", "-force_isolation", "-name",
                      "-use_equivalence", "-update"},
    "set_level_shifter": {"-domain", "-elements", "-exclude_elements",
                          "-location", "-threshold", "-rule", "-applies_to",
                          "-update"},
    "set_retention": {"-domain", "-elements", "-exclude_elements",
                      "-retention_supply", "-retention_power_net",
                      "-retention_ground_net", "-save_signal",
                      "-restore_signal", "-update"},
    "set_repeater": {"-domain", "-elements", "-repeater_supply", "-location",
                     "-driver_type", "-sense", "-inverted", "-repeater_signal",
                     "-repeater_isolation_supply", "-update"},
    "set_isolation_control": {"-domain", "-isolation_signal", "-isolation_sense",
                              "-isolation_condition", "-isolation_power_net",
                              "-isolation_ground_net", "-location", "-update"},
    "set_retention_control": {"-domain", "-retention_signal", "-save_signal",
                              "-restore_signal", "-update"},
    "set_level_shifter_control": {"-domain", "-level_shifter_signal",
                                  "-location", "-update"},
    "set_repeater_control": {"-domain", "-repeater_signal", "-location", "-update"},
    "set_domain_supply_net": {"-primary_power_net", "-primary_ground_net", "-update"},
    "set_port_attributes": {"-ports", "-elements", "-applies_to",
                            "-driver_supply", "-receiver_supply",
                            "-clamp_value", "-sink_off_clamp",
                            "-source_off_clamp", "-unconnected",
                            "-repeater_supply", "-attribute", "-update"},
    "set_equivalent": {"-nets", "-ports", "-sets", "-update"},
    "update_supply_net": {"-resolve", "-update"},
    "update_supply_set": {"-function", "-power", "-ground", "-update"},
    "map_isolation_cell": {"-domain", "-lib_cells", "-elements", "-update"},
    "map_level_shifter_cell": {"-domain", "-lib_cells", "-elements", "-update"},
    "map_retention_cell": {"-domain", "-lib_cells", "-elements", "-update"},
    "map_power_switch": {"-domain", "-lib_cells", "-elements", "-update"},
    "upf_promote": {"-net", "-port", "-set", "-domain", "-update"},
    "upf_demote": {"-net", "-port", "-set", "-domain", "-update"},
}

# Options whose absence is a hard error (UPF-003).
#
# Each entry is a tuple of *requirements*; each requirement is a tuple of
# interchangeable spellings, and satisfying any one of them is enough. A bare
# string is a single-spelling requirement. IEEE 1801 defines both the 2.1/3.0
# and the 3.1+ spelling for several switch options, so demanding one exact
# token would reject a legal file.
_REQUIRED_OPTIONS = {
    "set_isolation": ("-domain",),
    "set_level_shifter": ("-domain",),
    "set_retention": ("-domain",),
    "set_repeater": ("-domain",),
    "set_isolation_control": ("-domain",),
    "set_retention_control": ("-domain",),
    "set_level_shifter_control": ("-domain",),
    "set_repeater_control": ("-domain",),
    "add_pst_state": ("-pst",),
    "add_state_transition": ("-next_state",),
    "create_power_switch": (
        ("-input_supply", "-input_supply_port"),
        ("-output_supply", "-output_supply_port"),
    ),
}

#: UPF versions the model builder understands (UPF-004).
_SUPPORTED_VERSIONS = ("2.1", "3.0", "3.1", "4.0")

#: Plain Tcl that may legitimately appear in a ``.upf`` file. A UPF file *is* a
#: Tcl script, and real-world power intent uses shell constructs to build it:
#:
#:     set CURRENT_SCOPE [set_scope btb]
#:     load_upf BTB.upf
#:     set_scope ${CURRENT_SCOPE}
#:
#: None of these are UPF commands. Reporting them via UPF-001 manufactures an
#: error on a valid file, so they are skipped rather than modelled.
_TCL_NOT_UPF = frozenset({
    "set", "unset", "expr", "if", "else", "elseif", "foreach", "for", "while",
    "proc", "return", "break", "continue", "source", "puts", "puts_stderr",
    "list", "lindex", "llength", "lappend", "lset", "lrange", "lsearch",
    "lreverse", "lsort", "lunique", "join", "split", "concat", "string",
    "regexp", "regsub", "format", "incr", "append", "subst", "eval",
    "uplevel", "namespace", "variable", "array", "dict", "info", "catch",
    "file", "glob", "open", "close", "gets", "read", "exec", "error",
    "package", "apply", "switch", "trace", "global", "exit",
})

#: Legacy UPF 1.0/2.0 command forms (UPF-005).
_DEPRECATED_FORMS = {
    "add_power_state": "UPF 2.1 replaced add_power_state with create_pst + add_pst_state",
}

#: Commands that stay safe to model when one option value was unreadable.
#: Their declaration is literal (name and kind are known) and the unknown
#: option only annotates it, so keeping the supply in the graph avoids
#: manufacturing "unconnected/undefined" cascades. Every other command is
#: skipped when a Tcl value could not be resolved: judging an object whose
#: identity, state or ownership is unknown is exactly how UPF-010/013/015/
#: 020/073 cascades are invented.
_TCL_PARTIAL_SAFE = frozenset({"create_supply_port", "create_supply_net"})


def _track_definition(model: PowerIntentModel, kind: str, name: str, line: int,
                      key: Optional[str] = None) -> None:
    """Record a definition under its scoped key (default: current scope)."""
    if key is None:
        key = model.scope_key(name)
    prev = model.definitions.get(key)
    if prev is not None and prev["kind"] == kind:
        model.duplicate_definitions.append({
            "name": name, "kind": kind,
            "old_line": prev["line"], "new_line": line,
        })
        return
    if prev is None:
        model.definitions[key] = {"kind": kind, "line": line}


def _track_reference(model: PowerIntentModel, kind: str, name: str, line: int,
                     scope: Optional[str] = None,
                     key: Optional[str] = None) -> None:
    """Record a reference under the key it actually resolves to.

    Supply references are resolved through the model's scoped keys (exact
    key, then scope-aware lookup) before falling back to the raw
    current-scope key; an undeclared reference keeps that fallback so a
    genuine unknown supply is still reported.
    """
    if not name:
        return
    if key is None:
        ref_scope = scope if scope is not None else model.current_scope
        key = model.scope_key(name, ref_scope)
        if kind == "supply":
            resolved = _resolve_supply_key(model, name, ref_scope)
            if resolved is not None:
                key = resolved
    model.references.append({
        "kind": kind, "name": name,
        "key": key, "line": line,
    })


def _tokenize(record: CommandRecord) -> List[str]:
    """Tokenize a command record with a bounded Tcl-aware splitter.

    Keeps brace/bracket/quote groups together (in their source spelling) so
    multi-word arguments like ``{cpu1 cpu2}`` remain one argument. Consumers
    that read an argument as a Tcl list go through :func:`tcl_list_elements`,
    which understands nested braces and quoted elements.
    """
    try:
        return tcl_raw_words(record.text)
    except Exception:  # never let a malformed record crash the build
        return record.text.split()


def _normalize_scope(path: str) -> str:
    """Resolve ``.`` and ``..`` components of a UPF scope path.

    ``set_scope ..`` is how real UPF returns to the enclosing scope after
    loading a child (AnyCore RamConfigurable.upf). Treating ``..`` as an
    ordinary name composed ``PARTITIONED.ram_partitioned/..`` and keyed every
    later declaration under it, so references to the child never matched.
    A leading ``/`` marks an absolute path and is preserved.
    """
    if not path:
        return "."
    absolute = path.startswith("/")
    parts: List[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    joined = "/".join(parts)
    if absolute:
        return "/" + joined if joined else "/"
    return joined or "."


#: Supply tables tried, in order, when resolving a generic supply reference.
#: Nets first: a net is the object connectivity rules compare against, and a
#: port of the same name is a separate declaration.
_SUPPLY_TABLES = ("supply_nets", "supply_ports", "supply_sets")


def _scope_norm(scope: Optional[str]) -> str:
    """Normalized scope path ('' means the top scope).

    ``PowerIntentModel.scope_key`` keeps a leading ``/`` for absolute scopes
    while most UPF names are written without one; normalization lets a lookup
    treat ``/fs1/btb`` and ``fs1/btb`` as the same scope.
    """
    s = (scope or "").strip().strip("/")
    return "" if s in ("", ".") else s


def _scope_spellings(scope: Optional[str]) -> List[str]:
    """Both spellings a scope may have in a key: ``a/b`` and ``/a/b``."""
    s = _scope_norm(scope)
    if not s:
        return [""]
    return [s, f"/{s}"]


def _resolve_scoped_key(table: dict, name: Optional[str], scope: Optional[str],
                        bare_fallback: bool = False) -> Optional[str]:
    """Resolve a UPF object reference to a key in ``table``.

    Resolution mirrors IEEE 1801 scoping: an exact key first (as written, so
    an already-qualified path wins), then the name read relative to the
    current scope walking child -> parent -> top. A path-like name that still
    misses is matched against a *unique* key suffix. ``bare_fallback`` also
    accepts a unique bare name; it is used for domain references, whose key is
    the domain's own name even when the reference is an instance-qualified
    path (``INST_LOOP[0].ram_instance/PD_PART0`` -> ``PD_PART0``).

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
    cur = _scope_norm(scope)
    while cur:
        for prefix in _scope_spellings(cur):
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


def _bare_name_matches(table: dict, name: Optional[str]) -> List[str]:
    """Keys in ``table`` whose final path component equals ``name``'s."""
    if not name:
        return []
    bare = name.strip().strip("/").rsplit("/", 1)[-1]
    return sorted(k for k in table if k.rsplit("/", 1)[-1] == bare)


def _resolve_pst_key(model: PowerIntentModel, name: Optional[str],
                     scope: Optional[str], line: Optional[int] = None,
                     command: str = "") -> Optional[str]:
    """Resolve a PST reference to its scoped key.

    Resolution order mirrors UPF scoping: an exact key as written, then the
    current scope walking child -> parent -> top, then a unique bare name.
    An ambiguous bare name is never guessed: the candidates are recorded on
    the syntax ledger and ``None`` is returned.
    """
    if not name:
        return None
    key = _resolve_scoped_key(model.psts, name, scope)
    if key is not None:
        return key
    matches = _bare_name_matches(model.psts, name)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and line is not None:
        model.syntax_issues.append({
            "rule": "SCOPE", "support": "PARTIAL", "line": line,
            "message": (f"Ambiguous PST reference '{name}' on '{command}': "
                        f"matches {', '.join(matches)}; target not guessed."),
        })
    return None


def _resolve_supply_key(model: PowerIntentModel, name: Optional[str],
                        scope: Optional[str]) -> Optional[str]:
    """Resolve a supply reference to a declared net/port/set key, or None."""
    for table_name in _SUPPLY_TABLES:
        table = getattr(model, table_name, None) or {}
        key = _resolve_scoped_key(table, name, scope)
        if key is not None:
            return key
    return None


def _domain_effective_scope(dom: PowerDomain) -> str:
    """Scope a domain's supplies live in.

    ``create_power_domain PD -scope s`` states where the domain's elements
    (and so its supplies) are; without it the domain lives in the scope the
    command was issued in. A relative ``-scope`` composes onto that scope,
    like every other UPF name.
    """
    base = _normalize_scope(dom.scope or ".")
    elem = (dom.element_scope or "").strip()
    if not elem:
        return base
    elem = _normalize_scope(elem)
    if elem.startswith("/") or base in (".", ""):
        return elem
    if elem == base or elem.startswith(base + "/"):
        return elem
    return _normalize_scope(f"{base}/{elem}")


def _resolve_domain_scope(model: PowerIntentModel, ref: Optional[str],
                          cmd: str, name: str, line: int) -> str:
    """Scope for a supply declared with ``-domain ref``.

    Resolves the domain reference (exact key, scope walk, unique bare name)
    and returns the domain's effective scope. An unresolvable reference keeps
    the current scope and is recorded on the syntax ledger instead of being
    guessed.
    """
    if not ref:
        return model.current_scope
    key = _resolve_scoped_key(model.domains, ref, model.current_scope,
                              bare_fallback=True)
    if key is None:
        model.syntax_issues.append({
            "rule": "SCOPE", "support": "PARTIAL", "line": line,
            "message": (f"Unresolved -domain '{ref}' on '{cmd} {name}': "
                        f"kept in current scope '{model.current_scope}'."),
        })
        return model.current_scope
    return _domain_effective_scope(model.domains[key])


def _identity_unresolved(rec: CommandRecord, tokens: List[str]) -> bool:
    """True when the command's *identity* depends on unexecuted Tcl.

    The identity is the command name plus its first positional argument - the
    parts that decide what object a command creates or which scope it enters.
    Modelling ``create_power_domain $PD`` as a domain literally named ``$PD``
    invents an object and cascades UPF-020/010/073 onto it.
    """
    if not rec.unresolved_words or not tokens:
        return False
    identity = {0}
    for i, tok in enumerate(tokens[1:], start=1):
        if not tok.startswith("-"):
            identity.add(i)
            break
    return any(i in identity for i in rec.unresolved_words)


def _drop_unresolved(tokens: List[str], unresolved: tuple) -> List[str]:
    """Remove unresolved option values (and the option that introduced them).

    A command whose *name* resolved can still be modelled: the unreadable
    option is dropped rather than guessed, so ``create_supply_port VDD
    -domain $PD`` still declares port VDD.
    """
    drop = set(unresolved)
    out: List[str] = []
    for i, tok in enumerate(tokens):
        if i in drop:
            if out and out[-1].startswith("-") and (i - 1) not in drop:
                out.pop()
            continue
        out.append(tok)
    return out


def _record_tcl_marker(model: PowerIntentModel, rec: CommandRecord) -> None:
    """Record unexecuted Tcl on the support-boundary ledger.

    ``syntax_issues`` is the model's syntax/reference bookkeeping list; no
    rule dispatches on ``rule="TCL"``, so this never becomes a finding. The
    support boundary reads the TCL_EXECUTION_REQUIRED entries and reports
    them, which is the honest status: the command was seen but not resolved.
    """
    model.syntax_issues.append({
        "rule": "TCL",
        "support": "TCL_EXECUTION_REQUIRED",
        "line": rec.line,
        "message": "Tcl not executed: " + ", ".join(rec.unresolved),
    })


def _resolve_connection_targets(model: PowerIntentModel) -> None:
    """Reduce exactly-resolved scoped targets to the declared object's name.

    The model keys supply ports and sets by scoped name (``sub/VDD``) while
    the connectivity rule compares connect targets against the objects'
    *bare* names (``VDD``). A target that resolves to a declared port/set is
    the same object under a longer spelling; keeping the path made the rule
    report a false "unknown target". Resolution is scope-aware (exact key,
    then child -> parent -> top from the net's scope). Nets are deliberately
    excluded - aliasing a net to a bare name could manufacture a
    self-connection (UPF-015). Unresolved targets are left untouched so a
    genuine unknown reference is still reported.
    """
    for net in model.supply_nets.values():
        resolved: List[str] = []
        for target in net.connected_to:
            t = target.strip("{}")
            obj = None
            for table in (model.supply_ports, model.supply_sets):
                key = _resolve_scoped_key(table, t, net.scope)
                if key is not None:
                    obj = table[key]
                    break
            resolved.append(obj.name if obj is not None else target)
        net.connected_to = resolved


def build_model(records: List[CommandRecord]) -> PowerIntentModel:
    """Build a power-intent model from preprocessed command records.

    Scope is per-file state. A file that never issues ``set_scope`` starts at
    the top scope rather than inheriting the previous file's cursor, and a
    file pulled in by ``load_upf <f> -scope <s>`` starts in ``<s>`` — IEEE 1801
    lets a child inherit the scope it is loaded into instead of repeating
    ``set_scope``. Without this, the model depended on the order files were
    listed on the command line.
    """
    model = PowerIntentModel()
    # child-file basename -> scope established by a prior `load_upf -scope`.
    file_scope: dict = {}
    last_file: Optional[str] = None
    # Scoped key of the most recent create_pst — the "current table" context
    # that add_state_transition applies to (IEEE 1801 gives it no -pst
    # option). The key, not the bare name: same-named tables in different
    # scopes are distinct objects.
    last_pst_key: Optional[str] = None
    for rec in records:
        if rec.file != last_file:
            model.current_scope = _normalize_scope(
                file_scope.get(os.path.basename(rec.file or ""), "."))
            last_file = rec.file
            last_pst_key = None
        model.commands_seen += 1
        if rec.file:
            # File-aware provenance: line numbers repeat across files, so a
            # line-only index would lose which file each command came from.
            # insort keeps each file's line list sorted; the membership check
            # keeps it de-duplicated when several commands share a line.
            lines = model.record_locations.setdefault(rec.file, [])
            if rec.line not in lines:
                insort(lines, rec.line)
            model.record_file_names.add(os.path.basename(rec.file))
            # Unambiguous (file, line) -> command text, for provenance.
            model.record_texts.setdefault(f"{rec.file}::{rec.line}", rec.text)
        try:
            tokens = _tokenize(rec)
        except Exception:
            tokens = []
        if not tokens:
            continue
        if rec.unresolved:
            _record_tcl_marker(model, rec)
            if _identity_unresolved(rec, tokens):
                # The command's name/scope depends on Tcl that was not run.
                # Skipping it (rather than modelling a placeholder) keeps
                # dependent rules from judging an object that may not exist.
                continue
            filtered = _drop_unresolved(tokens, rec.unresolved_words)
            if not filtered:
                continue
            if filtered != tokens and filtered[0].lower() not in _TCL_PARTIAL_SAFE:
                # A value could not be read and this command is not a pure
                # declaration: its state/ownership would be half-known, and
                # dependent rules would draw hard conclusions from it.
                continue
            tokens = filtered
        cmd = tokens[0].lower()
        args = tokens[1:]
        # Ordinary Tcl that appears inside a real .upf file: variable
        # assignment, `source`, `puts`, loop/list constructs, and so on. These
        # are not UPF commands and not defects — reporting them as UPF-001
        # "unknown command" invents a finding on legal input. Real files use
        # them (e.g. `set SCOPE [set_scope btb]` / `source ./common.upf`).
        if cmd in _TCL_NOT_UPF:
            continue
        if cmd not in _SUPPORTED:
            model.unsupported_commands.append(f"{cmd} ({rec.file}:{rec.line})")
            continue
        _syntax_check(model, cmd, tokens, rec)
        _record_option_usage(model, cmd, args, rec)
        seen_loads = len(model.load_upf_events)
        last_pst_key = _dispatch(model, cmd, args, rec, last_pst_key)
        # `load_upf` scopes the child: record basename -> child scope so the
        # boundary above enters that file in the right scope.
        for ev in model.load_upf_events[seen_loads:]:
            if ev.get("loaded"):
                file_scope[os.path.basename(ev["loaded"])] = ev.get("child_scope") or "."
    _apply_control_bindings(model)
    _resolve_connection_targets(model)
    return model


def _apply_control_bindings(model: PowerIntentModel) -> None:
    """Merge set_*_control bindings into the strategies they control.

    Control commands may legally precede or follow their strategy, so bindings
    are collected separately and applied after the full walk.
    """
    for iso in model.isolation:
        ctl = model.isolation_controls.get(iso.domain)
        if not ctl:
            continue
        if ctl.get("signal"):
            iso.control_signal = ctl["signal"]
        if ctl.get("sense"):
            iso.control_sense = ctl["sense"]
        if ctl.get("condition"):
            iso.control_condition = ctl["condition"]
        if ctl.get("power_net"):
            iso.control_power_net = ctl["power_net"]
        if ctl.get("ground_net"):
            iso.control_ground_net = ctl["ground_net"]
        if ctl.get("location"):
            iso.control_location = ctl["location"]
    for ret in model.retentions:
        ctl = model.retention_controls.get(ret.domain)
        if ctl and ctl.get("signal"):
            ret.control_signal = ctl["signal"]
    for ls in model.level_shifters:
        ctl = model.level_shifter_controls.get(ls.domain)
        if not ctl:
            continue
        if ctl.get("signal"):
            ls.control_signal = ctl["signal"]
        if ctl.get("location"):
            ls.control_location = ctl["location"]
    for rep in model.repeaters:
        ctl = model.repeater_controls.get(rep.domain)
        if not ctl:
            continue
        if ctl.get("signal"):
            rep.control_signal = ctl["signal"]
        if ctl.get("location"):
            rep.control_location = ctl["location"]


def _syntax_check(model: PowerIntentModel, cmd: str, tokens: List[str], rec: CommandRecord) -> None:
    """Record deterministic syntax-layer issues (UPF-002/003/004/005/006)."""
    line = rec.line
    text = rec.text

    # UPF-006 - unbalanced braces / brackets / unterminated quote.
    balance = {"{": 0, "[": 0, '"': 0}
    for ch in text:
        if ch in balance:
            balance[ch] += 1
        elif ch == "}":
            balance["{"] -= 1
        elif ch == "]":
            balance["["] -= 1
    if balance["{"] or balance["["] or balance['"']:
        model.syntax_issues.append({
            "rule": "UPF-006", "support": "VALIDATED", "line": line,
            "message": f"Malformed Tcl: unbalanced braces/brackets/quotes in "
                       f"'{cmd}' (balance {balance}).",
        })

    # UPF-002 - illegal option.
    legal = _LEGAL_OPTIONS.get(cmd, set())
    for tok in tokens[1:]:
        # A multi-word token is a Tcl group's value ("-foo bar"), not an
        # option word; only a single bare word can be an option.
        if tok.startswith("-") and " " not in tok and tok not in legal \
                and not tok[1:2].isdigit():
            model.syntax_issues.append({
                "rule": "UPF-002", "support": "VALIDATED", "line": line,
                "message": f"Illegal option '{tok}' for command '{cmd}'.",
            })

    # UPF-003 - missing required argument.
    for requirement in _REQUIRED_OPTIONS.get(cmd, ()):
        # A requirement is either a single option or a group of interchangeable
        # spellings; the group passes if any member is present.
        spellings = (requirement,) if isinstance(requirement, str) else requirement
        if not any(opt in tokens for opt in spellings):
            # Report the first (canonical) spelling so the message stays stable.
            model.syntax_issues.append({
                "rule": "UPF-003", "support": "VALIDATED", "line": line,
                "message": f"Missing required argument '{spellings[0]}' for "
                           f"command '{cmd}'.",
            })

    # UPF-004 - unsupported version.
    if cmd == "upf_version":
        version = tokens[1] if len(tokens) > 1 else ""
        if version not in _SUPPORTED_VERSIONS:
            model.syntax_issues.append({
                "rule": "UPF-004", "support": "VALIDATED", "line": line,
                "message": f"UPF version '{version or '(none)'}' is not "
                           f"supported (supported: {', '.join(_SUPPORTED_VERSIONS)}).",
            })

    # UPF-005 - deprecated legacy syntax.
    if cmd in _DEPRECATED_FORMS:
        model.syntax_issues.append({
            "rule": "UPF-005", "support": "VALIDATED", "line": line,
            "message": f"'{cmd}' is deprecated: {_DEPRECATED_FORMS[cmd]}.",
        })


def _get_opt(args: List[str], opt: str, default: Optional[str] = None) -> Optional[str]:
    for i, a in enumerate(args):
        if a == opt and i + 1 < len(args):
            return args[i + 1]
    return default


def _get_flag(args: List[str], flag: str) -> bool:
    return flag in args


def _supply_value(args: List[str], *opts: str) -> Optional[str]:
    """Resolve a supply reference, trying each option spelling in order.

    A value may be a bare name (``VDD``) or a Tcl pair carrying a port and a
    supply (``{vin VDD}``). The pair's *supply* is what later rules compare
    against declared nets and sets, so the grouping is unwrapped here rather
    than being carried forward as a literal token.
    """
    for opt in opts:
        val = _get_opt(args, opt)
        if val is None:
            continue
        parts = tcl_list_elements(val)
        if parts:
            return parts[-1] if len(parts) > 1 else parts[0]
        return None
    return None


def _supply_expr(value: Optional[str]) -> tuple:
    """Resolve a supply expression to ``(name, nested)``.

    IEEE 1801 lets a supply function be written directly (``vdd``) or as a
    structured expression (``{net vdd_ret_net}``). The name is the supply
    object either way; ``nested`` says the author wrapped it in a list, which
    matters because a flat reference check (UPF-010) cannot judge a structured
    object that may be declared in another scope.
    """
    parts = tcl_list_elements(value or "")
    if not parts:
        return None, False
    if len(parts) == 1:
        return parts[0], False
    return parts[-1], True


def _signal_pair(value: Optional[str]) -> tuple:
    """Split a retention/isolation control into ``(signal, sense)``.

    IEEE 1801 writes these as ``{sig polarity}`` - e.g.
    ``-save_signal {ret_en high}``. The signal half is what must resolve
    against the design; keeping the braced token means a lookup for the
    literal ``'{ret_en high}'`` can never match, so every such control read as
    "not a real signal". A bare name has no explicit polarity.
    """
    if value is None:
        return None, None
    parts = tcl_list_elements(value)
    if not parts:
        return None, None
    return parts[0], (parts[1] if len(parts) > 1 else None)


def _opt_any(args: List[str], *opts: str) -> Optional[str]:
    """First present value among ``opts``, respecting spelling order.

    ``_get_opt`` takes a single option (its third argument is a *default*,
    which is an easy way to silently mis-read an alias as a fallback value).
    """
    for opt in opts:
        val = _get_opt(args, opt)
        if val is not None:
            return val
    return None


def _pair_role(value: Optional[str]) -> Optional[str]:
    """Return the *role* (first) half of a ``{role name}`` pair, or None.

    A bare single-word value has no role half.
    """
    if value is None:
        return None
    parts = tcl_list_elements(value)
    return parts[0] if len(parts) > 1 else None


def _pair_value(value: Optional[str]) -> Optional[str]:
    """Reduce a ``{role name}`` pair to the *name* half.

    IEEE 1801 writes several switch/strategy arguments as a two-element Tcl
    list giving a port role and the signal at that port::

        -control_port {ctrl alPartitionActive_i[2] }

    The role (``ctrl``) names the *kind* of port, not the signal. Rules that
    check a control signal against the design must see ``alPartitionActive_i[2]``;
    keeping the braced pair intact made every such lookup miss and produced
    findings quoting ``{ctrl alPartitionActive_i[2]      }`` as if it were a
    signal name. A bare value (no braces, or a single word) passes through
    unchanged, so ``-control_port iso_en`` still works.
    """
    if value is None:
        return None
    parts = tcl_list_elements(value)
    if not parts:
        return None
    return parts[-1] if len(parts) > 1 else parts[0]


# ---------------------------------------------------------------------------
# -update merge policy
#
# IEEE 1801's -update asks a command to modify an object that already exists
# instead of declaring a new one. The builder applies one policy to every
# command that accepts it:
#
# * If the object exists, the declaration is merged into it in place: no
#   duplicate object, no UPF-013 duplicate-definition entry, and provenance
#   (declared_line / declared_file) stays at the first declaration.
# * If it does not exist, -update behaves like a plain declaration (create).
#   There is no object to update, and silently dropping the declaration would
#   lose the author's intent; there is no rule that could adjudicate an
#   "update of a missing object" error either.
# * Merge policy: only options present on the update command are applied.
#   Scalars take the new value, lists are unioned in order (existing first),
#   dicts are updated key by key, and presence flags are set-only (the grammar
#   has no negative form, so an update can turn a flag on but never off).
# ---------------------------------------------------------------------------


def _update_requested(args: List[str]) -> bool:
    """True when the command carries IEEE 1801's -update flag."""
    return _get_flag(args, "-update")


def _option_given(args: List[str], *opts: str) -> bool:
    """True when any spelling of an option appears on the command."""
    return any(a in opts for a in args)


def _merge_list(existing: List[str], new: List[str]) -> List[str]:
    """Ordered union: existing first, then new items not already present."""
    out = list(existing or [])
    for item in new or []:
        if item not in out:
            out.append(item)
    return out


def _merge_fields(old, new, args: List[str], spec) -> None:
    """Merge explicitly-given options of ``new`` onto ``old``.

    ``spec`` entries are ``(option(s), field, kind)`` with kind one of
    ``scalar`` (the new value wins), ``list`` (ordered union), ``dict``
    (key-wise update) or ``flag`` (set-only).
    """
    for opts, field, kind in spec:
        spellings = (opts,) if isinstance(opts, str) else opts
        if not _option_given(args, *spellings):
            continue
        if kind == "list":
            setattr(old, field, _merge_list(getattr(old, field),
                                           getattr(new, field)))
        elif kind == "dict":
            getattr(old, field).update(getattr(new, field) or {})
        elif kind == "flag":
            if getattr(new, field):
                setattr(old, field, True)
        else:
            setattr(old, field, getattr(new, field))


def _update_target_key(model: PowerIntentModel, table: dict, name: str,
                       scope: str, bare_fallback: bool = False) -> str:
    """Key an -update declaration addresses.

    A plain declaration is keyed at the scope it is issued in. ``-update``
    modifies an existing object, so the name is resolved like any other
    reference first (child -> parent -> top); only when nothing resolves does
    the declaration fall back to the current-scope key (the documented
    create-on-missing behavior).
    """
    key = _resolve_scoped_key(table, name, scope, bare_fallback=bare_fallback)
    return key if key is not None else model.scope_key(name, scope)


def _latest_strategy(strategies: list, scope: str, domain: str,
                     name: Optional[str] = None):
    """Most recently declared strategy matching (scope, domain[, name]).

    The list is in load order, so the last match is the object a later
    ``-update`` refers to. A named update must match the name too; an
    unnamed one targets the latest strategy for the domain.
    """
    for strategy in reversed(strategies):
        if strategy.scope != scope or strategy.domain != domain:
            continue
        if name is not None and getattr(strategy, "name", None) != name:
            continue
        return strategy
    return None


#: Field merge tables for -update on object and strategy commands.
_DOMAIN_UPDATE_FIELDS = (
    ("-elements", "elements", "list"),
    ("-exclude_elements", "exclude_elements", "list"),
    ("-include_scope", "include_scope", "flag"),
    ("-atomic", "atomic", "flag"),
    ("-scope", "element_scope", "scalar"),
    (("-primary_supply_set", "-supply"), "primary_supply_sets", "dict"),
)

_SWITCH_UPDATE_FIELDS = (
    (("-input_supply", "-input_supply_port"), "input_supply", "scalar"),
    (("-input_supply", "-input_supply_port"), "input_port_role", "scalar"),
    (("-output_supply", "-output_supply_port"), "output_supply", "scalar"),
    (("-output_supply", "-output_supply_port"), "output_port_role", "scalar"),
    ("-control_port", "control_port", "scalar"),
    ("-control_port", "control_port_role", "scalar"),
    ("-on_state", "on_state", "scalar"),
    ("-on_state", "on_state_supply", "scalar"),
    ("-on_state", "on_state_condition", "scalar"),
    ("-off_state", "off_state", "scalar"),
    ("-off_state", "off_state_condition", "scalar"),
    ("-domain", "domain", "scalar"),
)

_ISOLATION_UPDATE_FIELDS = (
    ("-elements", "elements", "list"),
    ("-exclude_elements", "exclude_elements", "list"),
    ("-clamp_value", "clamp_value", "scalar"),
    ("-location", "location", "scalar"),
    (("-isolation_supply", "-isolation_power_net"), "isolation_supply", "scalar"),
    ("-isolation_ground_net", "isolation_ground_net", "scalar"),
    ("-isolation_supply_set", "isolation_supply_set", "scalar"),
    ("-isolation_signal", "control_signal", "scalar"),
    ("-applies_to", "applies_to", "scalar"),
    ("-no_isolation", "no_isolation", "flag"),
    ("-source", "source", "flag"),
    ("-sink", "sink", "flag"),
    ("-diff_supply_only", "diff_supply_only", "flag"),
    ("-force_isolation", "force_isolation", "flag"),
    ("-use_equivalence", "use_equivalence", "flag"),
    ("-name", "name", "scalar"),
)

_LEVEL_SHIFTER_UPDATE_FIELDS = (
    ("-elements", "elements", "list"),
    ("-exclude_elements", "exclude_elements", "list"),
    ("-location", "location", "scalar"),
    ("-threshold", "threshold", "scalar"),
    ("-rule", "rule", "scalar"),
    ("-applies_to", "applies_to", "scalar"),
)

_RETENTION_UPDATE_FIELDS = (
    ("-elements", "elements", "list"),
    ("-exclude_elements", "exclude_elements", "list"),
    (("-retention_supply", "-retention_power_net"), "retention_supply", "scalar"),
    ("-retention_ground_net", "retention_ground_net", "scalar"),
    ("-save_signal", "save_signal", "scalar"),
    ("-save_signal", "save_signal_name", "scalar"),
    ("-save_signal", "save_signal_sense", "scalar"),
    ("-restore_signal", "restore_signal", "scalar"),
    ("-restore_signal", "restore_signal_name", "scalar"),
    ("-restore_signal", "restore_signal_sense", "scalar"),
)

_REPEATER_UPDATE_FIELDS = (
    ("-elements", "elements", "list"),
    ("-repeater_supply", "repeater_supply", "scalar"),
    ("-location", "location", "scalar"),
    ("-driver_type", "driver_type", "scalar"),
    ("-sense", "sense", "scalar"),
    ("-inverted", "inverted", "flag"),
    ("-repeater_signal", "signal", "scalar"),
    ("-repeater_isolation_supply", "isolation_supply", "scalar"),
)


def _record_option_usage(model: PowerIntentModel, cmd: str, args: List[str],
                         rec: CommandRecord) -> None:
    """Record accepted-but-unmodeled options used on this command.

    ``_LEGAL_OPTIONS`` is a grammar table, not a modelling claim. Without this
    record an option the builder accepts but never reads is silently dropped
    and the file still counts as VALIDATED; the support boundary reads
    ``model.unmodeled_options`` to report it as UNSUPPORTED instead. Modeled
    options are deliberately not recorded.
    """
    legal = _LEGAL_OPTIONS.get(cmd, set())
    seen = set()
    for tok in args:
        if not tok.startswith("-") or tok in seen or tok not in legal:
            continue
        if option_status(cmd, tok) != ACCEPTED_UNMODELED:
            continue
        seen.add(tok)
        model.unmodeled_options.append({
            "command": cmd, "option": tok, "line": rec.line, "file": rec.file,
        })


def _dispatch(model: PowerIntentModel, cmd: str, args: List[str], rec: CommandRecord,
              last_pst_key: Optional[str] = None) -> Optional[str]:
    """Apply one command. Returns the updated current-PST scoped key.

    ``add_state_transition`` has no ``-pst`` option in IEEE 1801 — it adds
    to the table currently being defined, so the ``create_pst`` that set
    that context has to be carried between commands. It is carried as the
    table's scoped key so a same-named table in another scope is never hit.
    """
    line = rec.line
    if cmd == "upf_version":
        model.upf_version = args[0] if args else None
    elif cmd == "set_design_top":
        model.design_top = args[0] if args else None
    elif cmd == "set_scope":
        # A relative scope composes onto the scope in effect; an absolute one
        # (leading '/') replaces it, and '.' resets to the top.
        #
        # Real hierarchical UPF relies on the relative form:
        #
        #     set_scope /fs1
        #     load_upf FetchStage1.upf        # child enters scope /fs1
        #     # ...inside the child:
        #     set_scope btb                    # -> /fs1/btb, not /btb
        #
        # Assigning absolutely dropped the parent prefix, so supplies declared
        # in the child were keyed 'btb/VDD' while the parent referenced
        # 'fs1/btb/VDD' — a UPF-024 false positive on every hierarchically
        # loaded block.
        #
        # A child file that merely *restates* the scope it was loaded into
        # (``set_scope core_a`` in core_a.upf) is an idempotent restatement,
        # not a descent, so it must not compose to 'core_a/core_a'.
        target = args[0] if args else "."
        current = _normalize_scope(model.current_scope or ".")
        if target in (".", ""):
            model.current_scope = "."
        elif target.startswith("/"):
            model.current_scope = _normalize_scope(target)
        elif current in (".", ""):
            model.current_scope = _normalize_scope(target)
        elif target == current or current.endswith("/" + target):
            # Already in this scope (or a child of it): the child file is
            # restating the scope it was loaded into, which is idempotent.
            model.current_scope = current
        else:
            model.current_scope = _normalize_scope(f"{current}/{target}")
        model.scope_changes.append({"scope": model.current_scope, "line": line})
    elif cmd == "create_power_domain":
        # The domain name is the first *positional* argument. Real UPF puts
        # flags before it (`create_power_domain -include_scope PD_RAM`), so
        # taking args[0] blindly named the domain "-include_scope" and the real
        # name was lost.
        name = next((a for a in args if not a.startswith("-")), "?")
        scope = model.current_scope
        dom = PowerDomain(name=name, scope=scope, declared_line=line,
                          declared_file=rec.file,
                          exclude_elements=_split_opt(args, "-exclude_elements"),
                          include_scope=_get_flag(args, "-include_scope"),
                          atomic=_get_flag(args, "-atomic"),
                          element_scope=_get_opt(args, "-scope"))
        dom.elements = _split_opt(args, "-elements")
        primary = _get_opt(args, "-primary_supply_set")
        if primary:
            dom.primary_supply_sets["primary"] = primary
            _track_reference(model, "supply", primary, line)
        # -supply {function ...} assignments
        for i, a in enumerate(args):
            if a == "-supply" and i + 1 < len(args):
                pair = _split_pair(args[i + 1])
                if len(pair) >= 2:
                    supply, nested = _supply_expr(pair[1])
                    if supply:
                        dom.primary_supply_sets[pair[0]] = supply
                        if not nested:
                            _track_reference(model, "supply", supply, line)
        if _update_requested(args):
            key = _update_target_key(model, model.domains, name, scope,
                                     bare_fallback=True)
            existing = model.domains.get(key)
            if existing is not None:
                _merge_fields(existing, dom, args, _DOMAIN_UPDATE_FIELDS)
            else:
                _track_definition(model, "domain", name, line, key=key)
                model.domains[key] = dom
        else:
            _track_definition(model, "domain", name, line)
            model.domains[model.scope_key(name, scope)] = dom
    elif cmd == "create_supply_net":
        name = args[0] if args else "?"
        direction = _get_opt(args, "-direction")
        resolve = _get_opt(args, "-resolve")
        domain = _get_opt(args, "-domain")
        # A supply created with -domain belongs to that domain's scope, not
        # to wherever the cursor happens to be. Unresolvable domains keep the
        # old current-scope behavior and are recorded, never guessed.
        supply_scope = _resolve_domain_scope(model, domain, cmd, name, line)
        update = _update_requested(args)
        key = (_update_target_key(model, model.supply_nets, name, supply_scope)
               if update else model.scope_key(name, supply_scope))
        existing = model.supply_nets.get(key)
        if existing is not None and (update or _get_flag(args, "-reuse")):
            # -reuse/-update: keep the existing net object (with its
            # connections and provenance) instead of replacing it with a
            # fresh declaration, and do not report the re-declaration as a
            # duplicate definition. Explicitly supplied attributes are
            # merged onto it.
            if _get_flag(args, "-reuse"):
                existing.reuse = True
            if direction:
                existing.direction = direction
            if resolve:
                existing.resolve = resolve
            if domain:
                existing.domain = domain
            if _get_flag(args, "-exclude"):
                existing.exclude = True
        else:
            net = SupplyNet(
                name=name,
                scope=supply_scope,
                declared_line=line,
                declared_file=rec.file,
                resolve=resolve,
                domain=domain,
                direction=direction,
                reuse=_get_flag(args, "-reuse"),
                exclude=_get_flag(args, "-exclude"),
            )
            net.connected_to = []
            _track_definition(model, "net", name, line, key=key)
            model.supply_nets[key] = net
    elif cmd == "create_supply_port":
        name = args[0] if args else "?"
        # Read the raw value: the "inout" default must not overwrite an
        # existing declaration's direction during -update.
        direction = _get_opt(args, "-direction")
        domain = _get_opt(args, "-domain")
        supply_scope = _resolve_domain_scope(model, domain, cmd, name, line)
        update = _update_requested(args)
        key = (_update_target_key(model, model.supply_ports, name, supply_scope)
               if update else model.scope_key(name, supply_scope))
        existing = model.supply_ports.get(key) if update else None
        if existing is not None:
            if direction:
                existing.direction = direction
            if domain:
                existing.domain = domain
        else:
            _track_definition(model, "port", name, line, key=key)
            model.supply_ports[key] = SupplyPort(
                name=name, scope=supply_scope,
                direction=direction if direction is not None else "inout",
                declared_line=line, declared_file=rec.file,
                domain=domain,
            )
    elif cmd == "create_supply_set":
        name = args[0] if args else "?"
        funcs: dict = {}
        for i, a in enumerate(args):
            if a == "-function" and i + 1 < len(args):
                pair = _split_pair(args[i + 1])
                if len(pair) >= 2:
                    supply, nested = _supply_expr(pair[1])
                    if not supply:
                        continue
                    funcs[pair[0]] = supply
                    if not nested:
                        _track_reference(model, "supply", supply, line)
        for opt in ("-power", "-ground"):
            val = _get_opt(args, opt)
            if val:
                supply, nested = _supply_expr(val)
                if supply:
                    funcs[opt.lstrip("-")] = supply
                    if not nested:
                        _track_reference(model, "supply", supply, line)
        update = _update_requested(args)
        key = (_update_target_key(model, model.supply_sets, name,
                                  model.current_scope)
               if update else model.scope_key(name, model.current_scope))
        existing = model.supply_sets.get(key) if update else None
        if existing is not None:
            existing.functions.update(funcs)
        else:
            _track_definition(model, "set", name, line, key=key)
            model.supply_sets[key] = SupplySet(
                name=name, scope=model.current_scope, functions=funcs,
                declared_line=line, declared_file=rec.file
            )
    elif cmd == "connect_supply_net":
        net = args[0] if args else None
        targets = _split_opt(args, "-ports") or _split_opt(args, "-nets")
        if net:
            # Resolve the net through the model's scoped keys first: a scoped
            # reference (INST_LOOP[0].ram_instance/VDD) names an existing net,
            # and creating a second top-level placeholder for it manufactured
            # phantom nets and self-connections (UPF-015).
            key = _resolve_scoped_key(model.supply_nets, net, model.current_scope)
            if key is None:
                key = model.scope_key(net, model.current_scope)
            entry = model.supply_nets.get(key)
            if entry is None:
                entry = SupplyNet(name=net, scope=model.current_scope, declared_line=line,
                                  declared_file=rec.file)
                model.supply_nets[key] = entry
            # One record per resolved target, so `-ports { A B }` connects to
            # both A and B. Appending the raw option value would carry the
            # braces into the model and make UPF-024 see one unknown target
            # named '{ A B }' instead of two known ports.
            for t in targets:
                _track_reference(model, "connect", t, line)
                entry.connected_to.append(t)
            resolve = _get_opt(args, "-resolve")
            if resolve:
                entry.connect_resolve = resolve
    elif cmd == "create_power_switch":
        name = args[0] if args else "?"
        on_name, on_supply, on_cond = _split_state_expr(_get_opt(args, "-on_state") or "")
        off_name, _off_supply, off_cond = _split_state_expr(_get_opt(args, "-off_state") or "")
        # IEEE 1801 defines two spellings: UPF 2.1/3.0 use -input_supply /
        # -output_supply (optionally a {-port supply} pair); UPF 3.1+ use
        # -input_supply_port / -output_supply_port. Accept either.
        in_supply = _supply_value(args, "-input_supply", "-input_supply_port")
        out_supply = _supply_value(args, "-output_supply", "-output_supply_port")
        switch = PowerSwitch(
            name=name,
            scope=model.current_scope,
            input_supply=in_supply,
            output_supply=out_supply,
            control_port=_pair_value(_get_opt(args, "-control_port")),
            control_port_role=_pair_role(_get_opt(args, "-control_port")),
            output_port_role=_pair_role(
                _opt_any(args, "-output_supply", "-output_supply_port")),
            input_port_role=_pair_role(
                _opt_any(args, "-input_supply", "-input_supply_port")),
            on_state=on_name or None,
            off_state=off_name or None,
            on_state_supply=on_supply or None,
            on_state_condition=on_cond,
            off_state_condition=off_cond,
            domain=_get_opt(args, "-domain"),
            declared_line=line,
            declared_file=rec.file,
        )
        if in_supply:
            _track_reference(model, "supply", in_supply, line)
        if out_supply:
            _track_reference(model, "supply", out_supply, line)
        update = _update_requested(args)
        key = (_update_target_key(model, model.switches, name,
                                  model.current_scope)
               if update else model.scope_key(name, model.current_scope))
        existing = model.switches.get(key) if update else None
        if existing is not None:
            _merge_fields(existing, switch, args, _SWITCH_UPDATE_FIELDS)
        else:
            _track_definition(model, "switch", name, line, key=key)
            model.switches[key] = switch
    elif cmd == "create_pst":
        name = args[0] if args else "?"
        update = _update_requested(args)
        key = (_update_target_key(model, model.psts, name, model.current_scope)
               if update else model.scope_key(name, model.current_scope))
        existing = model.psts.get(key) if update else None
        if existing is not None:
            # -update extends the table's supply columns (existing order
            # first) and keeps every state row already declared for it.
            if _option_given(args, "-supplies"):
                existing.supply_list = _merge_list(
                    existing.supply_list, _split_opt(args, "-supplies"))
        else:
            _track_definition(model, "pst", name, line, key=key)
            model.psts[key] = Pst(
                name=name, scope=model.current_scope, declared_line=line,
                supply_list=_split_opt(args, "-supplies"),
            )
        last_pst_key = key
    elif cmd == "add_pst_state":
        pst_name = _get_opt(args, "-pst")
        state_name = args[0] if args else None
        update = _update_requested(args)
        if pst_name and state_name:
            # Scope-aware target: exact key, then the current scope walking
            # up to the top, then a unique bare name. An ambiguous bare name
            # is recorded on the syntax ledger, never guessed.
            key = _resolve_pst_key(model, pst_name, model.current_scope,
                                   line, cmd)
            if key is not None:
                pst = model.psts[key]
            elif _bare_name_matches(model.psts, pst_name):
                # Ambiguous (already recorded): do not invent a third table
                # the state would silently land in.
                return last_pst_key
            else:
                # Not declared anywhere: the command defines the table at
                # the current scope (bare fixtures rely on this).
                key = model.scope_key(pst_name, model.current_scope)
                pst = Pst(name=pst_name, scope=model.current_scope,
                          declared_line=line)
                _track_definition(model, "pst", pst_name, line, key=key)
                model.psts[key] = pst
            from .power_model import PowerState

            supply_states: dict = {}
            # IEEE 1801 defines two accepted spellings for -state:
            #
            #   positional (real files, AnyCore):
            #       create_pst P -supplies { VDD VSS sw/vout }
            #       add_pst_state ON -pst P -state {ACTIVE ACTIVE OFF }
            #     -> entries map *by position* onto the -supplies list.
            #
            #   explicit pairs (also legal, used by this project's fixtures):
            #       add_pst_state ON -pst P -state {vdd ACTIVE vss ACTIVE}
            #     -> each entry names its supply.
            #
            # Reading the positional form as (name, value) pairs put a state
            # name in the supply slot, which made every state look
            # unreferenced (UPF-025/030) and produced self-referential findings
            # like "state 'ACTIVE' on supply 'ACTIVE'" (UPF-031).
            raw_states = []
            for i, a in enumerate(args):
                if a == "-state" and i + 1 < len(args):
                    raw_states.extend(_split_pair(args[i + 1]))

            pst_supplies = _split_opt(args, "-supplies") or \
                list(pst.supply_list)

            if len(raw_states) == 2 * len(pst_supplies) and pst_supplies:
                # Even count with no supply names given => explicit pairs.
                for j in range(0, len(raw_states) - 1, 2):
                    supply_states[raw_states[j]] = raw_states[j + 1]
            elif pst_supplies and len(raw_states) == len(pst_supplies):
                # Positional: one state per supply, in -supplies order.
                for supply, st in zip(pst_supplies, raw_states):
                    supply_states[supply] = st
            else:
                # No usable -supplies list (e.g. a bare fixture): fall back to
                # the historical pairwise reading rather than inventing a key.
                for j in range(0, len(raw_states) - 1, 2):
                    supply_states[raw_states[j]] = raw_states[j + 1]
            row = PowerState(
                name=state_name, supply_states=supply_states,
                is_directed=_get_flag(args, "-is_directed"),
                is_complete=_get_flag(args, "-complete"),
                declared_line=line,
            )
            existing_row = next(
                (s for s in reversed(pst.states) if s.name == state_name),
                None) if update else None
            if existing_row is not None:
                # -update merges into the row of the same name: per-supply
                # state values are the latest, flags are set-only.
                existing_row.supply_states.update(row.supply_states)
                existing_row.is_directed = (existing_row.is_directed
                                            or row.is_directed)
                existing_row.is_complete = (existing_row.is_complete
                                            or row.is_complete)
            else:
                pst.states.append(row)
    # Isolation / level shifter / retention are recorded as strategies.
    elif cmd == "set_isolation":
        from .power_model import IsolationStrategy

        domain = _get_opt(args, "-domain") or ""
        _track_reference(model, "domain", domain, line)
        iso = IsolationStrategy(
            domain=domain,
            elements=_split_opt(args, "-elements"),
            exclude_elements=_split_opt(args, "-exclude_elements"),
            clamp_value=_get_opt(args, "-clamp_value"),
            location=_get_opt(args, "-location", "self"),
            isolation_supply=_supply_value(
                args, "-isolation_supply",
                "-isolation_power_net"),
            isolation_ground_net=_get_opt(args, "-isolation_ground_net"),
            isolation_supply_set=_get_opt(args, "-isolation_supply_set"),
            control_signal=_get_opt(args, "-isolation_signal"),
            applies_to=_get_opt(args, "-applies_to", "outputs"),
            no_isolation=_get_flag(args, "-no_isolation"),
            source=_get_flag(args, "-source"),
            sink=_get_flag(args, "-sink"),
            diff_supply_only=_get_flag(args, "-diff_supply_only"),
            force_isolation=_get_flag(args, "-force_isolation"),
            use_equivalence=_get_flag(args, "-use_equivalence"),
            name=_get_opt(args, "-name"),
            declared_line=line,
            declared_file=rec.file,
            scope=model.current_scope,
        )
        target = (_latest_strategy(model.isolation, iso.scope, domain,
                                   iso.name if _option_given(args, "-name")
                                   else None)
                  if _update_requested(args) else None)
        if target is not None:
            _merge_fields(target, iso, args, _ISOLATION_UPDATE_FIELDS)
        else:
            model.isolation.append(iso)
    elif cmd == "set_level_shifter":
        from .power_model import LevelShifterStrategy

        domain = _get_opt(args, "-domain") or ""
        _track_reference(model, "domain", domain, line)
        ls = LevelShifterStrategy(
            domain=domain,
            elements=_split_opt(args, "-elements"),
            exclude_elements=_split_opt(args, "-exclude_elements"),
            location=_get_opt(args, "-location", "self"),
            threshold=_float_opt(args, "-threshold"),
            rule=_get_opt(args, "-rule", "low_to_high"),
            applies_to=_get_opt(args, "-applies_to", ""),
            declared_line=line,
            declared_file=rec.file,
            scope=model.current_scope,
        )
        target = (_latest_strategy(model.level_shifters, ls.scope, domain)
                  if _update_requested(args) else None)
        if target is not None:
            _merge_fields(target, ls, args, _LEVEL_SHIFTER_UPDATE_FIELDS)
        else:
            model.level_shifters.append(ls)
    elif cmd == "set_repeater":
        from .power_model import RepeaterStrategy

        domain = _get_opt(args, "-domain") or ""
        _track_reference(model, "domain", domain, line)
        rep = RepeaterStrategy(
            domain=domain,
            elements=_split_opt(args, "-elements"),
            repeater_supply=_get_opt(args, "-repeater_supply"),
            location=_get_opt(args, "-location", "self"),
            driver_type=_get_opt(args, "-driver_type", ""),
            sense=_get_opt(args, "-sense"),
            inverted=_get_flag(args, "-inverted"),
            signal=_get_opt(args, "-repeater_signal"),
            isolation_supply=_supply_value(
                args, "-repeater_isolation_supply"),
            declared_line=line,
            declared_file=rec.file,
            scope=model.current_scope,
        )
        target = (_latest_strategy(model.repeaters, rep.scope, domain)
                  if _update_requested(args) else None)
        if target is not None:
            _merge_fields(target, rep, args, _REPEATER_UPDATE_FIELDS)
        else:
            model.repeaters.append(rep)
    elif cmd == "set_retention":
        from .power_model import RetentionStrategy

        domain = _get_opt(args, "-domain") or ""
        _track_reference(model, "domain", domain, line)
        save_raw = _get_opt(args, "-save_signal")
        restore_raw = _get_opt(args, "-restore_signal")
        save_name, save_sense = _signal_pair(save_raw)
        restore_name, restore_sense = _signal_pair(restore_raw)
        ret = RetentionStrategy(
            domain=domain,
            elements=_split_opt(args, "-elements"),
            exclude_elements=_split_opt(args, "-exclude_elements"),
            retention_supply=_supply_value(
                args, "-retention_supply", "-retention_power_net"),
            retention_ground_net=_get_opt(args, "-retention_ground_net"),
            save_signal=save_raw,
            restore_signal=restore_raw,
            save_signal_name=save_name,
            save_signal_sense=save_sense,
            restore_signal_name=restore_name,
            restore_signal_sense=restore_sense,
            declared_line=line,
            declared_file=rec.file,
            scope=model.current_scope,
        )
        target = (_latest_strategy(model.retentions, ret.scope, domain)
                  if _update_requested(args) else None)
        if target is not None:
            _merge_fields(target, ret, args, _RETENTION_UPDATE_FIELDS)
        else:
            model.retentions.append(ret)
    # add_port_state / add_supply_state / add_power_state / add_state_transition
    #
    # add_power_state is deprecated (UPF-005 fires separately, from
    # _DEPRECATED_FORMS), but a deprecated command still *declares* a supply
    # state and the model has to record it. Skipping it left model.supply_states
    # empty, so UPF-025/030/032 could not fire for any file using the legacy
    # form -- the engine silently lost the declaration instead of judging it.
    elif cmd in ("add_port_state", "add_supply_state", "add_power_state"):
        from .power_model import SupplyState

        parent = args[0] if args else ""
        if cmd != "add_power_state":
            # add_port_state/add_supply_state take a supply by definition, so
            # the reference is safe to assert. add_power_state's element may
            # equally be a supply, a power domain or a PST name; asserting
            # kind="supply" for it manufactured UPF-010 errors against
            # *defined* domains ("Supply 'PD_CPU' is referenced but never
            # defined"), which is an error-grade, VALIDATED claim. Record the
            # declaration either way, but only assert the reference when the
            # element is unambiguously a supply.
            _track_reference(model, "supply", parent, line)
        update = _update_requested(args)
        for i, a in enumerate(args):
            if a == "-state" and i + 1 < len(args):
                pair = _split_pair(args[i + 1])
                if pair:
                    voltage = None
                    if len(pair) >= 2:
                        try:
                            voltage = float(pair[1])
                        except ValueError:
                            voltage = None
                    existing = next(
                        (s for s in reversed(model.supply_states)
                         if s.parent == parent and s.name == pair[0]),
                        None) if update else None
                    if existing is not None:
                        # -update: one record per (parent, state name); a
                        # declared voltage is the latest, absent keeps old.
                        if voltage is not None:
                            existing.voltage = voltage
                    else:
                        model.supply_states.append(
                            SupplyState(name=pair[0], parent=parent,
                                        voltage=voltage, declared_line=line)
                        )
    elif cmd == "add_state_transition":
        src = args[0] if args else _get_opt(args, "-state")
        dst = _get_opt(args, "-next_state")
        if src and dst:
            # IEEE 1801: add_state_transition carries no -pst option; it adds
            # to the table currently being defined (the most recent
            # create_pst in load order). Appending to every table would put
            # one designer's transition on unrelated power-state tables.
            #
            # The context is a scoped key, so an exact match wins even when a
            # same-named table exists in another scope. Without one the name
            # is resolved scope-aware (current scope, then a unique bare
            # name); an ambiguous bare name is reported, not guessed.
            pst = model.psts.get(last_pst_key) if last_pst_key else None
            ambiguous = False
            if pst is None and last_pst_key:
                name = last_pst_key.rsplit("/", 1)[-1]
                key = _resolve_pst_key(model, name, model.current_scope,
                                       line, cmd)
                pst = model.psts.get(key) if key else None
                ambiguous = len(_bare_name_matches(model.psts, name)) > 1
            if pst is None and not ambiguous:
                # No table in context: record on the most recently created
                # one in this scope, which is what a single-table file means.
                for candidate in reversed(list(model.psts.values())):
                    if candidate.scope == model.current_scope:
                        pst = candidate
                        break
            if pst is not None:
                pst.transitions.append((src, dst))
    # load_upf is followed in load order; nested loads recorded for scoping.
    # The loaded file name and any -supply mapping (local supply -> parent
    # supply) are recorded so hierarchical ownership and supply maps resolve.
    elif cmd == "load_upf":
        loaded = args[0] if args else None
        # -scope gives the scope the child UPF is loaded INTO; the -supply
        # mapping pairs the child's local supply with a supply in the parent
        # scope (the scope load_upf executes in). References are therefore
        # keyed to the parent scope, not the child scope, so the parent supply
        # resolves and the mapping is traceable.
        parent_scope = model.current_scope
        child_scope = _get_opt(args, "-scope", parent_scope) or parent_scope
        ev = {"scope": parent_scope, "line": line, "file": rec.file,
              "loaded": loaded, "child_scope": child_scope}
        if _update_requested(args):
            # The child file is not expanded here (the engine receives every
            # file's records already), so -update can only be carried on the
            # load event: it marks the load as an update of an existing
            # composition rather than a first load.
            ev["update"] = True
        for i, a in enumerate(args):
            if a == "-supply" and i + 1 < len(args):
                pair = _split_pair(args[i + 1])
                if len(pair) == 2:
                    ev["supply_map"] = {"local": pair[0], "parent": pair[1]}
                    # Identity of a supply map: scope + local scope + local
                    # supply. -update re-points the existing entry at the new
                    # parent supply instead of stacking a second map.
                    prior = next(
                        (m for m in reversed(model.supply_maps)
                         if m.get("scope") == parent_scope
                         and m.get("local_scope") == child_scope
                         and m.get("local") == pair[0]),
                        None) if _update_requested(args) else None
                    if prior is not None:
                        prior["parent"] = pair[1]
                    else:
                        model.supply_maps.append({
                            "scope": parent_scope,
                            "local_scope": child_scope,
                            "local": pair[0], "parent": pair[1], "line": line,
                            "file": rec.file,
                        })
                    # The parent supply must exist in the parent scope; the
                    # local supply is defined by the child UPF itself.
                    _track_reference(model, "supply", pair[1], line)
        model.load_upf_events.append(ev)
    elif cmd == "set_isolation_control":
        domain = _get_opt(args, "-domain") or ""
        ctl = model.isolation_controls.setdefault(domain, {})
        if _get_opt(args, "-isolation_signal"):
            ctl["signal"] = _get_opt(args, "-isolation_signal")
        if _get_opt(args, "-isolation_sense"):
            ctl["sense"] = _get_opt(args, "-isolation_sense")
        if _get_opt(args, "-isolation_condition"):
            ctl["condition"] = _get_opt(args, "-isolation_condition")
        if _get_opt(args, "-isolation_power_net"):
            ctl["power_net"] = _get_opt(args, "-isolation_power_net")
        if _get_opt(args, "-isolation_ground_net"):
            ctl["ground_net"] = _get_opt(args, "-isolation_ground_net")
        if _get_opt(args, "-location"):
            ctl["location"] = _get_opt(args, "-location")
        # Merge onto the strategy so rules see the control signal even when
        # the generator emits set_isolation_control as a separate command.
        for iso in reversed(model.isolation):
            if iso.domain == domain:
                iso.control_signal = ctl.get("signal") or iso.control_signal
                if ctl.get("sense"):
                    iso.control_sense = ctl["sense"]
                if ctl.get("condition"):
                    iso.control_condition = ctl["condition"]
                if ctl.get("power_net"):
                    iso.control_power_net = ctl["power_net"]
                if ctl.get("ground_net"):
                    iso.control_ground_net = ctl["ground_net"]
                if ctl.get("location"):
                    iso.control_location = ctl["location"]
                break
    elif cmd == "set_retention_control":
        domain = _get_opt(args, "-domain") or ""
        ctl = model.retention_controls.setdefault(domain, {})
        if _get_opt(args, "-retention_signal"):
            ctl["signal"] = _get_opt(args, "-retention_signal")
        if _get_opt(args, "-save_signal"):
            ctl["save_signal"] = _get_opt(args, "-save_signal")
        if _get_opt(args, "-restore_signal"):
            ctl["restore_signal"] = _get_opt(args, "-restore_signal")
        # Merge onto the strategy: save/restore belong to set_retention_control
        # in IEEE 1801, but rules read them from the strategy object.
        for ret in reversed(model.retentions):
            if ret.domain == domain:
                if ctl.get("signal"):
                    ret.control_signal = ctl["signal"]
                if ctl.get("save_signal"):
                    ret.save_signal = ctl["save_signal"]
                    ret.save_signal_name, ret.save_signal_sense = _signal_pair(
                        ctl["save_signal"])
                if ctl.get("restore_signal"):
                    ret.restore_signal = ctl["restore_signal"]
                    ret.restore_signal_name, ret.restore_signal_sense = \
                        _signal_pair(ctl["restore_signal"])
                break
    elif cmd == "set_level_shifter_control":
        domain = _get_opt(args, "-domain") or ""
        ctl = model.level_shifter_controls.setdefault(domain, {})
        if _get_opt(args, "-level_shifter_signal"):
            ctl["signal"] = _get_opt(args, "-level_shifter_signal")
        if _get_opt(args, "-location"):
            ctl["location"] = _get_opt(args, "-location")
        for ls in reversed(model.level_shifters):
            if ls.domain != domain:
                continue
            if ctl.get("signal"):
                ls.control_signal = ctl["signal"]
            if ctl.get("location"):
                ls.control_location = ctl["location"]
            break
    elif cmd == "set_repeater_control":
        domain = _get_opt(args, "-domain") or ""
        ctl = model.repeater_controls.setdefault(domain, {})
        if _get_opt(args, "-repeater_signal"):
            ctl["signal"] = _get_opt(args, "-repeater_signal")
        if _get_opt(args, "-location"):
            ctl["location"] = _get_opt(args, "-location")
        for rep in reversed(model.repeaters):
            if rep.domain != domain:
                continue
            if ctl.get("signal"):
                rep.control_signal = ctl["signal"]
            if ctl.get("location"):
                rep.control_location = ctl["location"]
            break
    elif cmd == "set_equivalent":
        names = (_split_opt(args, "-nets") or _split_opt(args, "-ports")
                 or _split_opt(args, "-sets"))
        target = None
        if _update_requested(args):
            # -update grows the most recent equivalence group that shares a
            # name with this declaration (groups are sets, so overlap is the
            # identity). No overlap (or no group) creates a new record.
            wanted = set(names)
            target = next(
                (eq for eq in reversed(model.equivalences)
                 if wanted & set(eq.get("names") or [])), None)
        if target is not None:
            target["names"] = _merge_list(target["names"], names)
        else:
            model.equivalences.append({"names": names, "line": line})
    elif cmd == "update_supply_net":
        name = args[0] if args else None
        if name:
            key = _resolve_scoped_key(model.supply_nets, name,
                                      model.current_scope)
            if key is None:
                key = model.scope_key(name, model.current_scope)
            entry = model.supply_nets.get(key)
            if entry is None:
                _track_definition(model, "net", name, line, key=key)
                entry = SupplyNet(
                    name=name, scope=model.current_scope, declared_line=line)
                model.supply_nets[key] = entry
            # -resolve updates the net's resolution function in place; the
            # net may already exist (that is the point of `update_`).
            resolve = _get_opt(args, "-resolve")
            if resolve:
                entry.resolve = resolve
    elif cmd == "update_supply_set":
        name = args[0] if args else None
        if name:
            key = _resolve_scoped_key(model.supply_sets, name,
                                      model.current_scope)
            if key is None:
                key = model.scope_key(name, model.current_scope)
            entry = model.supply_sets.get(key)
            if entry is None:
                entry = SupplySet(name=name, scope=model.current_scope,
                                  declared_line=line)
                _track_definition(model, "set", name, line, key=key)
                model.supply_sets[key] = entry
            for i, a in enumerate(args):
                if a == "-function" and i + 1 < len(args):
                    pair = _split_pair(args[i + 1])
                    if len(pair) >= 2:
                        supply, nested = _supply_expr(pair[1])
                        if not supply:
                            continue
                        entry.functions[pair[0]] = supply
                        if not nested:
                            _track_reference(model, "supply", supply, line)
            for opt in ("-power", "-ground"):
                val = _get_opt(args, opt)
                if val:
                    supply, nested = _supply_expr(val)
                    if supply:
                        entry.functions[opt.lstrip("-")] = supply
                        if not nested:
                            _track_reference(model, "supply", supply, line)
    elif cmd in ("map_isolation_cell", "map_level_shifter_cell", "map_retention_cell",
                "map_power_switch"):
        record = {
            "cmd": cmd,
            "domain": _get_opt(args, "-domain"),
            "lib_cells": _split_opt(args, "-lib_cells"),
            "elements": _split_opt(args, "-elements"),
            "scope": model.current_scope,
            "line": line,
            "file": rec.file,
        }
        target = None
        if _update_requested(args):
            # Identity of a mapping: command + scope + domain. An update
            # merges into the most recent matching record instead of
            # stacking a second mapping for the same object.
            target = next(
                (m for m in reversed(model.library_mappings)
                 if m.get("cmd") == cmd
                 and m.get("scope") == model.current_scope
                 and m.get("domain") == record["domain"]), None)
        if target is not None:
            target["lib_cells"] = _merge_list(target.get("lib_cells"),
                                              record["lib_cells"])
            target["elements"] = _merge_list(target.get("elements"),
                                             record["elements"])
        else:
            model.library_mappings.append(record)
    elif cmd in ("upf_promote", "upf_demote"):
        name = (_get_opt(args, "-net") or _get_opt(args, "-port")
                or _get_opt(args, "-set") or _get_opt(args, "-domain")
                or (args[0] if args else ""))
        event = {"op": cmd[4:], "name": name,
                 "scope": model.current_scope, "line": line}
        # -update re-declares the same hierarchy operation: the event is
        # already on the model (identity: op + name + scope), so it is kept
        # once instead of being recorded twice.
        target = next(
            (ev for ev in reversed(model.hierarchy_events)
             if ev.get("op") == event["op"]
             and ev.get("name") == event["name"]
             and ev.get("scope") == event["scope"]),
            None) if _update_requested(args) else None
        if target is None:
            model.hierarchy_events.append(event)
    elif cmd == "set_domain_supply_net":
        name = args[0] if args else None
        if name:
            # The domain may be named by an instance-qualified path even
            # though its key is the domain's own name (AnyCore:
            # INST_LOOP[0].ram_instance/PD_PART0 -> PD_PART0). Resolve it
            # first; only an unresolvable name falls back to the old
            # create-at-current-scope behavior.
            dom_key = _resolve_scoped_key(model.domains, name,
                                          model.current_scope,
                                          bare_fallback=True)
            if dom_key is not None:
                dom = model.domains[dom_key]
            else:
                key = model.scope_key(name, model.current_scope)
                dom = model.domains.get(key)
                if dom is None:
                    dom = PowerDomain(name=name, scope=model.current_scope,
                                      declared_line=line)
                    _track_definition(model, "domain", name, line)
                    model.domains[key] = dom
            dom_scope = _domain_effective_scope(dom)
            pp = _get_opt(args, "-primary_power_net")
            pg = _get_opt(args, "-primary_ground_net")
            if pp:
                # Keep the raw spelling on the domain (rules and relations
                # compare it against switch outputs written the same way),
                # but record the reference under the key it resolves to.
                dom.primary_supply_sets["primary_power_net"] = pp
                _track_reference(model, "supply", pp, line, scope=dom_scope)
            if pg:
                dom.primary_supply_sets["primary_ground_net"] = pg
                _track_reference(model, "supply", pg, line, scope=dom_scope)
    elif cmd == "set_port_attributes":
        # Collect leading non-option tokens as targets (legacy form) plus
        # standard IEEE 1801 -ports / -elements lists.
        attr = _get_opt(args, "-attribute")
        applies_to = _get_opt(args, "-applies_to")
        driver_supply = _supply_value(args, "-driver_supply")
        receiver_supply = _supply_value(args, "-receiver_supply")
        repeater_supply = _supply_value(args, "-repeater_supply")
        clamp_value = _get_opt(args, "-clamp_value")
        sink_off_clamp = _get_opt(args, "-sink_off_clamp")
        source_off_clamp = _get_opt(args, "-source_off_clamp")
        unconnected = _get_flag(args, "-unconnected")

        for sup in (driver_supply, receiver_supply, repeater_supply):
            if sup:
                _track_reference(model, "supply", sup, line)

        leading: List[str] = []
        for tok in args:
            if tok.startswith("-"):
                break
            leading.append(tok)
        targets: List[str] = []
        for name in " ".join(leading).replace(",", " ").split():
            if name and name not in targets:
                targets.append(name)
        for opt_name in ("-ports", "-elements"):
            for name in _split_opt(args, opt_name):
                if name and name not in targets:
                    targets.append(name)

        attr_tokens: List[str] = []
        if attr:
            attr_tokens.append(attr)
        for key, val in (
            ("driver_supply", driver_supply),
            ("receiver_supply", receiver_supply),
            ("repeater_supply", repeater_supply),
            ("clamp_value", clamp_value),
            ("sink_off_clamp", sink_off_clamp),
            ("source_off_clamp", source_off_clamp),
        ):
            if val:
                attr_tokens.append(f"{key}:{val}")
        if unconnected:
            attr_tokens.append("unconnected")

        rec_targets = targets if targets else (["*"] if applies_to else [])
        record = {
            "targets": rec_targets,
            "applies_to": applies_to,
            "attribute": attr,
            "driver_supply": driver_supply,
            "receiver_supply": receiver_supply,
            "repeater_supply": repeater_supply,
            "clamp_value": clamp_value,
            "sink_off_clamp": sink_off_clamp,
            "source_off_clamp": source_off_clamp,
            "unconnected": unconnected,
            "scope": model.current_scope,
            "line": line,
            "file": rec.file,
        }
        target = None
        if _update_requested(args) and rec_targets:
            # Identity of a port-attribute record: scope + target list. The
            # matching record is merged (supplied values win) and the target's
            # attribute tokens are unioned, never appended a second time.
            target = next(
                (r for r in reversed(model.port_attribute_records)
                 if r.get("scope") == model.current_scope
                 and r.get("targets") == rec_targets), None)
        if target is not None:
            for field, value in record.items():
                if field in ("targets", "scope", "line", "file"):
                    continue
                if value not in (None, False, [], ""):
                    target[field] = value
            for name in targets:
                bucket = model.port_attributes.setdefault(name, [])
                bucket[:] = _merge_list(bucket, attr_tokens or [""])
        else:
            for name in targets:
                bucket = model.port_attributes.setdefault(name, [])
                if attr_tokens:
                    bucket.extend(attr_tokens)
                else:
                    bucket.append("")
            if rec_targets:
                model.port_attribute_records.append(record)

    return last_pst_key


def _split_pair(value: str) -> List[str]:
    """Split a Tcl list value like ``{power vdd}`` or ``{ON 1.0}`` into words."""
    return tcl_list_elements(value)


def _split_state_expr(value: str):
    """Parse a power-switch state triple ``{name supply {condition}}``.

    Returns ``(state_name, supply_port, condition_tokens)``. A bare state name
    (no supply/condition) is tolerated and yields empty supply/condition.
    """
    parts = tcl_list_elements(value or "")
    if not parts:
        return "", "", []
    name = parts[0]
    supply = parts[1] if len(parts) > 1 else ""
    cond_tokens: List[str] = []
    for part in parts[2:]:
        cond_tokens.extend(t for t in tcl_list_elements(part) if t)
    return name, supply, cond_tokens


def _split_opt(args: List[str], opt: str) -> List[str]:
    val = _get_opt(args, opt)
    if not val:
        return []
    # Parse the argument as a Tcl list so ``{u1 u2}`` yields ``["u1", "u2"]``
    # and nested/quoted forms keep their grouping (mirrors Tcl, which reads
    # the option's string value as a list). Commas are treated as separators
    # for the legacy flat spelling ``{u1, u2}``.
    return [e for e in tcl_list_elements(val.replace(",", " ")) if e]


def _float_opt(args: List[str], opt: str) -> Optional[float]:
    val = _get_opt(args, opt)
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


__all__ = ["build_model"]