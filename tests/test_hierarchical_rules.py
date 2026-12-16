"""Hierarchical UPF analysis - scope-aware identity end to end.

Pins the Phase 2 behavior:

- UPF-096/097 only claim NETLIST_REQUIRED when no design context is supplied
  or the event's scope cannot be resolved in the hierarchy;
- UPF-099 validates each side of a load_upf -supply map in *its own* scope;
- supply maps propagate parent power states into mapped child supplies for
  cross-state and multi-PST composition analysis;
- domain relations keep same-named domains/supplies in sibling scopes apart;
- flat designs keep their single-scope output.
"""

from __future__ import annotations

import os
import tempfile

from upf_insight.engine.engine import validate
from upf_insight.model.builder import build_model
from upf_insight.model.relations import derive_domain_relations
from upf_insight.preprocess.upf_preprocess import preprocess

EXAMPLES = "tests/examples"


def _write(suffix: str, text: str) -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


NETLIST = """
module soc_top(input clk);
    child u_child (.clk(clk));
endmodule

module child(input clk);
endmodule
"""

NETLIST_WITHOUT_SCOPE = """
module soc_top(input clk);
endmodule
"""


def _rules(result, code):
    return [f for f in result.check.findings if f.rule == code]


# ── UPF-096 / UPF-097: netlist decides whether the scope is verifiable ─────

def test_upf096_stays_netlist_required_without_a_netlist():
    upf = _write(".upf", """
upf_version 3.0
set_design_top soc_top
create_supply_net vdd -resolve port
set_scope u_child
upf_demote vdd -net vdd
""")
    findings = _rules(validate([upf]), "UPF-096")
    assert findings
    assert all(f.support == "NETLIST_REQUIRED" for f in findings)


def test_upf096_scope_resolved_with_netlist_is_not_netlist_required():
    upf = _write(".upf", """
upf_version 3.0
set_design_top soc_top
create_supply_net vdd -resolve port
set_scope u_child
upf_demote vdd -net vdd
""")
    netlist = _write(".v", NETLIST)
    findings = _rules(validate([upf], netlist=netlist), "UPF-096")
    assert findings
    assert not [f for f in findings if f.support == "NETLIST_REQUIRED"]
    assert all(f.support == "VALIDATED" for f in findings)


def test_upf096_scope_absent_from_netlist_stays_netlist_required():
    upf = _write(".upf", """
upf_version 3.0
set_design_top soc_top
create_supply_net vdd -resolve port
set_scope u_child
upf_demote vdd -net vdd
""")
    netlist = _write(".v", NETLIST_WITHOUT_SCOPE)
    findings = _rules(validate([upf], netlist=netlist), "UPF-096")
    assert findings
    assert all(f.support == "NETLIST_REQUIRED" for f in findings)
    assert any("not in the design hierarchy" in f.message for f in findings)


def test_upf097_stays_netlist_required_without_a_netlist():
    upf = _write(".upf", """
upf_version 3.0
set_design_top soc_top
set_scope u_child
load_upf child.upf -scope u_child
""")
    findings = _rules(validate([upf]), "UPF-097")
    assert findings
    assert all(f.support == "NETLIST_REQUIRED" for f in findings)


def test_upf097_scope_resolved_with_netlist_is_not_netlist_required():
    upf = _write(".upf", """
upf_version 3.0
set_design_top soc_top
set_scope u_child
load_upf child.upf -scope u_child
""")
    netlist = _write(".v", NETLIST)
    findings = _rules(validate([upf], netlist=netlist), "UPF-097")
    assert findings
    assert not [f for f in findings if f.support == "NETLIST_REQUIRED"]
    assert all(f.support == "VALIDATED" for f in findings)


# ── UPF-099: each side of the supply map is validated in its own scope ─────

def test_upf099_local_supply_in_other_child_scope_does_not_validate():
    upf = _write(".upf", """
upf_version 3.0
set_design_top top
create_supply_net vdd_top -resolve port
set_scope b
create_supply_net vdd -resolve port
set_scope .
set_scope a
load_upf a.upf -scope a -supply {vdd vdd_top}
""")
    findings = _rules(validate([upf]), "UPF-099")
    assert len(findings) == 1
    message = findings[0].message
    # The same-named supply declared in b must NOT satisfy the map in a.
    assert "local 'vdd' not defined in child scope 'a'" in message
    assert "parent" not in message


def test_upf099_same_name_defined_in_the_mapped_child_scope_validates():
    upf = _write(".upf", """
upf_version 3.0
set_design_top top
create_supply_net vdd_top -resolve port
set_scope b
create_supply_net vdd -resolve port
set_scope .
set_scope a
create_supply_net vdd -resolve port
load_upf a.upf -scope a -supply {vdd vdd_top}
""")
    assert not _rules(validate([upf]), "UPF-099")


def test_upf099_parent_side_resolves_only_in_its_own_scope():
    upf = _write(".upf", """
upf_version 3.0
set_design_top top
set_scope b
create_supply_net vdd_top -resolve port
set_scope .
set_scope a
create_supply_net vdd -resolve port
load_upf a.upf -scope a -supply {vdd vdd_top}
""")
    # vdd_top exists only in child scope b - it cannot be the parent supply
    # of a map executed in scope a (the parent side belongs to load_upf's
    # own scope and resolves upward from there, never sideways into b).
    findings = _rules(validate([upf]), "UPF-099")
    assert len(findings) == 1
    assert "parent 'vdd_top' not defined in scope 'a'" in findings[0].message


# ── Supply-map propagation: parent state drives the mapped child supply ───

def _mapped_cross_state_upf(load_map: bool) -> str:
    load = ("load_upf core.upf -scope core -supply {vdd_local vdd}\n"
            if load_map else "")
    return f"""
upf_version 3.0
set_design_top top
create_supply_port vdd_aon -direction in
create_supply_net vdd_aon -resolve port
connect_supply_net vdd_aon -ports vdd_aon
create_supply_net vdd -resolve net
create_power_switch sw_top -input_supply_port vdd_aon -output_supply_port vdd \\
    -control_port pwr_en -on_state {{on vdd {{pwr_en}}}} \\
    -off_state {{off vdd {{!pwr_en}}}}
create_power_domain PD_AON -elements {{u_aon}}
set_domain_supply_net PD_AON -primary_power_net vdd_aon
add_port_state vdd -state {{ON 1.0}} -state {{OFF 0.0}}
add_port_state vdd_aon -state {{ON 1.0}}
set_scope core
create_supply_port vdd_local -direction in
create_supply_net vdd_local -resolve port
connect_supply_net vdd_local -ports vdd_local
create_power_domain PD -elements {{u_core}}
set_domain_supply_net PD -primary_power_net vdd_local
set_scope .
{load}create_pst pst_top -supplies {{vdd vdd_aon}}
add_pst_state S_ON -pst pst_top -state {{vdd ON vdd_aon ON}}
add_pst_state S_OFF -pst pst_top -state {{vdd OFF vdd_aon ON}}
add_state_transition S_ON -next_state S_OFF
"""


def test_mapped_child_domain_follows_parent_supply_state():
    upf = _write(".upf", _mapped_cross_state_upf(load_map=True))
    events = [e for e in validate([upf]).pst.cross_state_events
              if e["type"] == "power_down" and e["domain"] == "PD"]
    assert events, "mapped child domain must follow the parent supply OFF"
    assert events[0]["from"] == "ON" and events[0]["to"] == "OFF"


def test_unmapped_child_domain_does_not_follow_parent_supply_state():
    upf = _write(".upf", _mapped_cross_state_upf(load_map=False))
    events = [e for e in validate([upf]).pst.cross_state_events
              if e["type"] == "power_down" and e["domain"] == "PD"]
    assert not events, "without a supply map the child supply is unrelated"


# ── Multi-PST hierarchical composition ────────────────────────────────────

def _composition_upf(child_off_state: str) -> str:
    return f"""
upf_version 3.0
set_design_top top
create_supply_port vdd_p -direction in
create_supply_net vdd_p -resolve port
add_port_state vdd_p -state {{ON 1.0}} -state {{OFF 0.0}}
create_pst pst_top -supplies {{vdd_p}}
add_pst_state TOP_ON -pst pst_top -state {{vdd_p ON}}
add_pst_state TOP_OFF -pst pst_top -state {{vdd_p OFF}}
set_scope core
create_supply_port vdd_c -direction in
create_supply_net vdd_c -resolve port
add_port_state vdd_c -state {{ON 1.0}} -state {{OFF 0.0}}
create_pst pst_core -supplies {{vdd_c}}
add_pst_state TOP_ON -pst pst_core -state {{vdd_c ON}}
add_pst_state TOP_OFF -pst pst_core -state {{vdd_c {child_off_state}}}
set_scope .
load_upf core.upf -scope core -supply {{vdd_c vdd_p}}
"""


def test_inconsistent_child_pst_row_produces_a_deterministic_event():
    upf = _write(".upf", _composition_upf("ON"))
    first = validate([upf]).pst.composition_events
    second = validate([upf]).pst.composition_events
    assert first == second
    assert len(first) == 1
    ev = first[0]
    assert ev["type"] == "supply_state_inconsistent"
    assert ev["pst"] == "pst_core"
    assert ev["state"] == "TOP_OFF"
    assert ev["scope"] == "core"
    assert ev["supply"] == "vdd_c"
    assert ev["mapped_parent"] == "vdd_p"
    assert ev["parent_pst"] == "pst_top"
    assert ev["parent_state"] == "TOP_OFF"
    assert ev["parent_value"] == "OFF"


def test_consistent_child_pst_rows_produce_no_event():
    upf = _write(".upf", _composition_upf("OFF"))
    assert validate([upf]).pst.composition_events == []


def test_composition_inconsistency_is_reported_as_a_validated_error():
    upf = _write(".upf", _composition_upf("ON"))
    findings = [f for f in _rules(validate([upf]), "UPF-097")
                if f.severity == "error"]
    assert len(findings) == 1
    assert findings[0].support == "VALIDATED"
    assert "inconsistent hierarchical composition" in findings[0].message


# ── Domain relations: same-named domains in sibling scopes stay distinct ──

def _sibling_domains_upf() -> str:
    block = """
set_scope {scope}
create_supply_port vdd_aon -direction in
create_supply_net vdd_aon -resolve port
connect_supply_net vdd_aon -ports vdd_aon
create_supply_net vdd_sw -resolve net
create_power_domain PD_AON -elements {{u_aon}}
set_domain_supply_net PD_AON -primary_power_net vdd_aon
create_power_domain PD -elements {{u_core}}
set_domain_supply_net PD -primary_power_net vdd_sw
create_power_switch sw -input_supply_port vdd_aon -output_supply_port vdd_sw \\
    -control_port en
set_isolation iso -domain PD -isolation_supply vdd_aon -clamp_value 1 \\
    -isolation_signal iso_en
set_scope .
"""
    return ("upf_version 3.0\nset_design_top top\n"
            + block.format(scope="a")
            + block.format(scope="b"))


def test_domain_relations_keep_same_named_domains_distinct():
    model = build_model(preprocess(_sibling_domains_upf(), file="t.upf"))
    rel = derive_domain_relations(model)
    names = {d.name for d in rel.domains}
    assert {"a/PD", "b/PD", "a/PD_AON", "b/PD_AON"} <= names
    pairs = {(r.from_domain, r.to_domain) for r in rel.relations}
    # Each block's switch/isolation stay inside that block.
    assert ("a/PD_AON", "a/PD") in pairs
    assert ("b/PD_AON", "b/PD") in pairs
    assert not [p for p in pairs if p[0].startswith("a/") and p[1].startswith("b/")]
    assert not [p for p in pairs if p[0].startswith("b/") and p[1].startswith("a/")]
    # Supply sharing is keyed by scoped identity, so the repeated `vdd_aon`
    # does not merge the two blocks.
    assert rel.supply_sharing["a/vdd_aon"] == ["a/PD_AON"]
    assert rel.supply_sharing["b/vdd_aon"] == ["b/PD_AON"]


# ── Flat regression: single-scope output unchanged ───────────────────────

FLAT_UPF = """
upf_version 3.0
set_design_top top
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
connect_supply_net vdd -ports vdd
create_supply_net vdd_sw -resolve net
create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw \\
    -control_port en
create_power_domain PD_AON -elements {u_aon}
set_domain_supply_net PD_AON -primary_power_net vdd
create_power_domain PD -elements {u_core}
set_domain_supply_net PD -primary_power_net vdd_sw
set_isolation iso -domain PD -isolation_supply vdd -clamp_value 1 \\
    -isolation_signal iso_en
create_pst pst -supplies {vdd vdd_sw}
add_pst_state S_ON -pst pst -state {vdd ON vdd_sw ON}
add_pst_state S_OFF -pst pst -state {vdd ON vdd_sw OFF}
add_state_transition S_ON -next_state S_OFF
"""


def test_flat_design_relations_and_cross_state_unchanged():
    upf = _write(".upf", FLAT_UPF)
    result = validate([upf])
    rel = result.relations
    assert rel.architecture == "FLAT"
    assert {d.scope for d in rel.domains} == {"."}
    # Flat supply keys stay bare - no scope prefix leaks into single-scope
    # output.
    assert set(rel.supply_sharing) == {"vdd", "vdd_sw"}
    labels = {(r.from_domain, r.to_domain): r.label for r in rel.relations}
    assert labels[("PD_AON", "PD")] == "SW"
    assert "ISO" in labels[("PD", "PD_AON")]
    # Cross-state keeps the flat power-down event.
    downs = [e for e in result.pst.cross_state_events
             if e["type"] == "power_down" and e["domain"] == "PD"]
    assert downs and downs[0]["receivers"] == ["PD_AON"]
    # No composition events without a second PST / supply map.
    assert result.pst.composition_events == []


def test_flat_hierarchical_fixture_output_unchanged():
    result = validate([os.path.join(EXAMPLES, "flat_multidomain",
                                    "flat_multidomain.upf")])
    types = {d.name: d.type for d in result.relations.domains}
    assert types == {"PD_AON": "ALWAYS_ON", "PD_A": "SWITCHABLE",
                     "PD_B": "SWITCHABLE", "PD_C": "SWITCHABLE",
                     "PD_SRAM": "ALWAYS_ON"}
    assert "vss" in result.relations.supply_sharing

# -- Absolute scope spelling: `/u_a` and `u_a` name the same scope -----------

def test_absolute_scope_keys_resolve_in_pst_analyzer():
    """set_scope /u_a stores `/u_a/PD` keys; analyzer lookups normalize the
    leading slash and must still resolve them (and walk up to parents)."""
    from upf_insight.engine.pst.analyzer import (
        _resolve_domain_key,
        _resolve_supply_key,
    )

    model = build_model(preprocess("""
upf_version 3.0
set_design_top soc_top
set_scope /u_a
create_supply_net vdd -resolve port
create_power_domain PD -elements {u_leaf}
set_domain_supply_net PD -primary_power_net vdd
""", file="abs_scope.upf"))

    assert "/u_a/PD" in model.domains
    assert "/u_a/vdd" in model.supply_nets
    assert _resolve_domain_key(model, "PD", "/u_a") == "/u_a/PD"
    assert _resolve_supply_key(model, "/u_a", "vdd") == "/u_a/vdd"
    # Child scope walks up to the supply declared in the absolute parent.
    assert _resolve_supply_key(model, "/u_a/u_child", "vdd") == "/u_a/vdd"
