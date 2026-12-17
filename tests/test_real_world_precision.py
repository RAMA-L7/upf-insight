"""Precision regressions for the dominant ambiguous rules on real-world UPF.

Each changed rule gets one positive case (it still fires on a real defect /
real advisory) and one negative case (it stays quiet once the premise is
disproved). Motivated by the AnyCore corpus triage: 843 findings, none of them
errors, dominated by rules that repeated one unproven fact per object.
"""

from upf_insight.engine.engine import validate_records
from upf_insight.preprocess.upf_preprocess import preprocess


def _check(text: str):
    return validate_records(preprocess(text, file="t.upf"))


def _findings(text: str, rule: str):
    return [f for f in _check(text).check.findings if f.rule == rule]


def _check_files(*specs):
    recs = []
    for name, text in specs:
        recs.extend(preprocess(text, file=name))
    return validate_records(recs)


HEADER = """upf_version 3.0
set_design_top top
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
connect_supply_net vdd -ports vdd
create_supply_port vss -direction in
create_supply_net vss -resolve port
connect_supply_net vss -ports vss
"""


# ── UPF-016: one finding per unverifiable scope target ─────────────────────


def test_upf016_repeated_scope_target_reported_once():
    text = HEADER + "set_scope core_a\nset_scope ..\nset_scope core_a\n"
    findings = _findings(text, "UPF-016")
    assert len(findings) == 1
    assert "core_a" in findings[0].message


def test_upf016_top_scope_is_silent():
    assert not _findings(HEADER + "set_scope top\n", "UPF-016")


# ── UPF-022: only genuinely unbound supply nets are orphaned ───────────────


def test_upf022_orphan_net_fires():
    findings = _findings(
        HEADER + "create_supply_net orphan_vdd -resolve net\n", "UPF-022")
    assert len(findings) == 1
    assert "orphan_vdd" in findings[0].message


def test_upf022_consumed_but_undriven_net_fires():
    text = HEADER + """
create_supply_net vdd_iso -resolve net
create_supply_set iso_ss -function {power vdd_iso} -function {ground vss}
"""
    findings = _findings(text, "UPF-022")
    assert any("vdd_iso" in f.message for f in findings)


def test_upf022_switch_output_and_domain_primary_not_orphan():
    text = HEADER + """
create_supply_net vdd_sw -resolve net
create_power_switch sw -input_supply_port vdd \
    -output_supply_port vdd_sw -control_port en
create_power_domain PD -elements {u1}
set_domain_supply_net PD -primary_power_net vdd_sw -primary_ground_net vss
"""
    messages = [f.message for f in _findings(text, "UPF-022")]
    assert not any("vdd_sw" in m for m in messages)


# ── UPF-025: switch-output states are derived, not "unused" ────────────────


def test_upf025_unreferenced_state_fires():
    assert _findings(HEADER + "add_supply_state PON -state {ON 1.0}\n",
                     "UPF-025")


def test_upf025_switch_output_state_is_not_unused_noise():
    text = HEADER + """
create_supply_net vdd_sw -resolve net
create_power_switch sw -input_supply_port vdd \
    -output_supply_port vdd_sw -control_port en
add_port_state sw/vout -state {ACTIVE 1.1} -state {OFF off}
"""
    assert not _findings(text, "UPF-025")


# ── UPF-040: the PST decides when it can ───────────────────────────────────

ISO_ON_VDD = HEADER + """
create_power_domain PD -elements {u1}
set_domain_supply_net PD -primary_power_net vdd -primary_ground_net vss
set_isolation iso -domain PD -isolation_power_net vdd \
    -applies_to outputs -clamp_value 0
"""


def test_upf040_unmodeled_supply_is_advisory():
    findings = _findings(ISO_ON_VDD, "UPF-040")
    assert findings
    assert all(f.severity == "warning" for f in findings)
    assert all(f.support == "PARTIAL" for f in findings)


def test_upf040_pst_proving_always_on_is_silent():
    text = ISO_ON_VDD + """
add_port_state vdd -state {ON 1.0}
create_pst pst -supplies {vdd}
add_pst_state S_ON -pst pst -state {ON}
"""
    assert not _findings(text, "UPF-040")


def test_upf040_pst_off_state_is_reported():
    text = ISO_ON_VDD + """
add_port_state vdd -state {ON 1.0} -state {OFF off}
create_pst pst -supplies {vdd}
add_pst_state S_ON -pst pst -state {ON}
add_pst_state S_OFF -pst pst -state {OFF}
"""
    findings = _findings(text, "UPF-040")
    assert findings
    assert "can power down" in findings[0].message


# ── UPF-044: one advisory per applies_to, not per strategy ─────────────────


def test_upf044_aggregates_strategies_per_applies_to():
    text = HEADER + """
create_power_domain PD1 -elements {u1}
create_power_domain PD2 -elements {u2}
set_isolation iso1 -domain PD1 -isolation_power_net vdd \
    -applies_to outputs -clamp_value 0
set_isolation iso2 -domain PD2 -isolation_power_net vdd \
    -applies_to outputs -clamp_value 0
"""
    findings = _findings(text, "UPF-044")
    assert len(findings) == 1
    assert "PD1" in findings[0].message and "PD2" in findings[0].message


def test_upf044_inouts_covered_is_silent():
    text = HEADER + """
create_power_domain PD -elements {u1}
set_isolation iso -domain PD -isolation_power_net vdd \
    -applies_to {outputs inouts} -clamp_value 0
"""
    assert not _findings(text, "UPF-044")


# ── UPF-047: isolation control always-on ───────────────────────────────────

ISO_CONTROL = HEADER + """
create_power_domain PD -elements {u1}
set_isolation iso -domain PD -isolation_power_net vdd \
    -applies_to outputs -clamp_value 0
set_isolation_control iso -domain PD -isolation_signal iso_en \
    -isolation_sense high
"""


def test_upf047_control_without_always_on_fires():
    findings = _findings(ISO_CONTROL, "UPF-047")
    assert len(findings) == 1
    assert "iso_en" in findings[0].message


def test_upf047_always_on_attribute_is_silent():
    text = ISO_CONTROL + "set_port_attributes iso_en -attribute {always_on true}\n"
    assert not _findings(text, "UPF-047")


# ── UPF-071: switch control always-on ──────────────────────────────────────

SWITCH = HEADER + """
create_supply_net vdd_sw -resolve net
create_power_switch sw -input_supply_port vdd \
    -output_supply_port vdd_sw -control_port en
"""


def test_upf071_switch_control_without_always_on_fires():
    findings = _findings(SWITCH, "UPF-071")
    assert len(findings) == 1
    assert "en" in findings[0].message


def test_upf071_always_on_attribute_is_silent():
    text = SWITCH + "set_port_attributes en -attribute {always_on true}\n"
    assert not _findings(text, "UPF-071")


# ── UPF-097: one no-netlist advisory per file ──────────────────────────────


def test_upf097_aggregates_compositions_without_netlist():
    text = HEADER + "load_upf a.upf -scope a\nload_upf b.upf -scope b\n"
    findings = _findings(text, "UPF-097")
    assert len(findings) == 1
    assert findings[0].support == "NETLIST_REQUIRED"
    assert "2 load_upf composition" in findings[0].message


def test_upf097_silent_without_composition():
    assert not _findings(HEADER, "UPF-097")


# ── UPF-100: one finding per missing child per validated file ─────────────


def test_upf100_groups_references_per_child():
    text = HEADER + "load_upf child.upf -scope a\nload_upf child.upf -scope b\n"
    findings = _findings(text, "UPF-100")
    assert len(findings) == 1
    assert "2 references" in findings[0].message


def test_upf100_silent_when_child_is_loaded():
    result = _check_files(
        ("top.upf", HEADER + "load_upf child.upf -scope child\n"),
        ("child.upf", "upf_version 3.0\n"),
    )
    assert not [f for f in result.check.findings if f.rule == "UPF-100"]
