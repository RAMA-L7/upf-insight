"""Tests for block-level UPF-Insight improvements."""

from __future__ import annotations

from upf_insight.diff.differ import diff_models
from upf_insight.engine.design.design_context import DesignContext
from upf_insight.engine.design.design_coverage import CONSTRAINED, analyze_design_coverage
from upf_insight.engine.design.netlist_parser import parse_verilog, parse_verilog_text
from upf_insight.engine.engine import validate_records
from upf_insight.engine.pst.analyzer import analyze_pst
from upf_insight.engine.trust.support_boundary import (
    NETLIST_REQUIRED,
    VALIDATED,
    compute_support_boundary,
)
from upf_insight.model.builder import build_model
from upf_insight.model.relations import derive_domain_relations
from upf_insight.preprocess.upf_preprocess import preprocess


def _validate(upf_text: str, design: DesignContext | None = None):
    return validate_records(preprocess(upf_text, file="block.upf"), design=design)


# ── 1. UPF-082: Per-signal & level-shifter crossing coverage ─────────────────

_CROSSING_DESIGN = DesignContext.from_dict({
    "instances": {
        "u_cpu": {"module": "cpu_core", "sequential": True},
        "u_io": {"module": "io_block", "sequential": False},
    },
    "ports": ["clk", "iso_en", "ext_out"],
    "signals": {
        "sig_a": {"driver": "u_cpu", "receivers": ["u_io"]},
        "sig_b": {"driver": "u_cpu", "receivers": ["u_io"]},
        "ext_out": {"driver": "u_cpu", "receivers": []},
    },
    "pg_pins": {},
})


def test_upf082_flags_uncovered_signal_when_isolation_only_covers_subset():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd_ao -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_ao -resolve port
        create_supply_net vdd_sw -resolve net
        create_supply_net vss -resolve port
        connect_supply_net vdd_ao -ports vdd_ao
        connect_supply_net vss -ports vss
        create_power_switch sw -input_supply_port vdd_ao -output_supply_port vdd_sw -control_port iso_en
        create_power_domain PD_CPU -elements {u_cpu}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw -primary_ground_net vss
        create_power_domain PD_IO -elements {u_io}
        set_domain_supply_net PD_IO -primary_power_net vdd_ao -primary_ground_net vss
        set_isolation iso_a -domain PD_CPU -elements {sig_a} -isolation_supply vdd_ao -clamp_value 0 -isolation_signal iso_en -location parent
    """
    res = _validate(upf, design=_CROSSING_DESIGN)
    msgs = [f.message for f in res.check.findings if f.rule == "UPF-082"]
    assert any("sig_b" in m for m in msgs)
    assert any("ext_out" in m for m in msgs)
    assert not any("sig_a" in m for m in msgs)


def test_upf082_respects_exclude_elements_and_applies_to():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd_ao -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_ao -resolve port
        create_supply_net vdd_sw -resolve net
        create_supply_net vss -resolve port
        connect_supply_net vdd_ao -ports vdd_ao
        connect_supply_net vss -ports vss
        create_power_switch sw -input_supply_port vdd_ao -output_supply_port vdd_sw -control_port iso_en
        create_power_domain PD_CPU -elements {u_cpu}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw -primary_ground_net vss
        create_power_domain PD_IO -elements {u_io}
        set_domain_supply_net PD_IO -primary_power_net vdd_ao -primary_ground_net vss
        set_isolation iso_all -domain PD_CPU -exclude_elements {sig_b} -isolation_supply vdd_ao -clamp_value 0 -isolation_signal iso_en -location parent
        set_isolation iso_in -domain PD_CPU -elements {sig_b} -applies_to inputs -isolation_supply vdd_ao -clamp_value 0 -isolation_signal iso_en -location parent
    """
    res = _validate(upf, design=_CROSSING_DESIGN)
    msgs = [f.message for f in res.check.findings if f.rule == "UPF-082"]
    assert any("sig_b" in m for m in msgs)
    assert not any("sig_a" in m for m in msgs)
    assert not any("ext_out" in m for m in msgs)


def test_upf082_flags_uncovered_voltage_crossing_per_signal():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd_lo -direction in
        create_supply_port vdd_hi -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_lo -resolve port
        create_supply_net vdd_hi -resolve port
        create_supply_net vss -resolve port
        connect_supply_net vdd_lo -ports vdd_lo
        connect_supply_net vdd_hi -ports vdd_hi
        connect_supply_net vss -ports vss
        add_port_state vdd_lo -state {ON 0.9}
        add_port_state vdd_hi -state {ON 1.8}
        create_power_domain PD_CPU -elements {u_cpu}
        set_domain_supply_net PD_CPU -primary_power_net vdd_lo -primary_ground_net vss
        create_power_domain PD_IO -elements {u_io}
        set_domain_supply_net PD_IO -primary_power_net vdd_hi -primary_ground_net vss
        set_level_shifter ls_a -domain PD_CPU -elements {sig_a} -rule low_to_high -location parent
    """
    res = _validate(upf, design=_CROSSING_DESIGN)
    msgs = [f.message for f in res.check.findings if f.rule == "UPF-082"]
    assert any("sig_b" in m and "level-shifter" in m for m in msgs)
    assert not any("sig_a" in m for m in msgs)


# ── 2. UPF-083: Retention precision & netlist sequential detection ───────────

_RET_DESIGN = DesignContext.from_dict({
    "instances": {
        "u_seq1": {"module": "dff_a", "sequential": True},
        "u_seq2": {"module": "dff_b", "sequential": True},
        "u_comb": {"module": "mux2", "sequential": False},
    },
    "ports": ["clk", "save", "restore"],
    "signals": {},
    "pg_pins": {},
})


def test_upf083_whole_domain_retention_covers_all_sequential():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd_ao -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_ao -resolve port
        create_supply_net vdd_sw -resolve net
        create_supply_net vss -resolve port
        connect_supply_net vdd_ao -ports vdd_ao
        connect_supply_net vss -ports vss
        create_power_switch sw -input_supply_port vdd_ao -output_supply_port vdd_sw -control_port clk
        create_power_domain PD_CPU -elements {u_seq1 u_seq2 u_comb}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw -primary_ground_net vss
        set_retention ret_all -domain PD_CPU -retention_supply vdd_ao -save_signal {save high} -restore_signal {restore low}
    """
    res = _validate(upf, design=_RET_DESIGN)
    assert not any(f.rule == "UPF-083" for f in res.check.findings)


def test_upf083_exclude_elements_and_over_retention():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd_ao -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_ao -resolve port
        create_supply_net vdd_sw -resolve net
        create_supply_net vss -resolve port
        connect_supply_net vdd_ao -ports vdd_ao
        connect_supply_net vss -ports vss
        create_power_switch sw -input_supply_port vdd_ao -output_supply_port vdd_sw -control_port clk
        create_power_domain PD_CPU -elements {u_seq1 u_seq2 u_comb}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw -primary_ground_net vss
        set_retention ret_sub -domain PD_CPU -elements {u_seq1 u_seq2 u_comb} -exclude_elements {u_seq2} -retention_supply vdd_ao -save_signal {save high} -restore_signal {restore low}
    """
    res = _validate(upf, design=_RET_DESIGN)
    msgs = [f.message for f in res.check.findings if f.rule == "UPF-083"]
    assert any("u_seq2" in m and "not covered" in m for m in msgs)
    assert any("u_comb" in m and "over-retention" in m for m in msgs)
    assert not any("u_seq1" in m for m in msgs)


def test_netlist_parser_supports_liberty_sequential_cells():
    verilog = """
        module blk(input clk, input d, output q);
            MY_CUSTOM_FLOP u_custom (.CK(clk), .D(d), .Q(q));
            SDFFRQ_X1 u_std (.CK(clk), .D(d), .Q(q));
            INV_X1 u_inv (.A(d), .Y(q));
        endmodule
    """
    ctx, issues = parse_verilog_text(verilog, sequential_cells=["MY_CUSTOM_FLOP"])
    assert not issues
    assert ctx.instances["u_custom"].sequential is True
    assert ctx.instances["u_std"].sequential is True
    assert ctx.instances["u_inv"].sequential is False


# ── 3. set_port_attributes, relations, & bus/wildcard design coverage ────────

def test_set_port_attributes_ieee1801_options_and_bus_coverage():
    upf = """
        upf_version 3.0
        set_design_top cpu_top
        create_supply_port vdd_io -direction in
        create_supply_port vdd_ao -direction in
        create_supply_net vdd_io -resolve port
        create_supply_net vdd_ao -resolve port
        connect_supply_net vdd_io -ports vdd_io
        connect_supply_net vdd_ao -ports vdd_ao
        create_power_domain PD_AO -elements {u_ao}
        set_domain_supply_net PD_AO -primary_power_net vdd_ao
        set_port_attributes -ports {data_in} -driver_supply vdd_io
        set_port_attributes -ports {clk reset_n} -attribute {always_on true}
        set_port_attributes -ports {vdd_ao} -attribute {always_on true}
    """
    model = build_model(preprocess(upf, file="t.upf"))
    assert not any(s["rule"] == "UPF-002" for s in model.syntax_issues)
    assert len(model.port_attribute_records) == 3

    rel = derive_domain_relations(model)
    types = {d.name: d.type for d in rel.domains}
    assert types["PD_AO"] == "ALWAYS_ON"

    ctx, _ = parse_verilog("tests/fixtures/cpu.v")
    cov = analyze_design_coverage(model, ctx)
    by_port = {p.port: p for p in cov.ports}
    for bit in range(8):
        p = by_port[f"data_in[{bit}]"]
        assert p.status == CONSTRAINED
        assert p.driver_supply == "vdd_io"
    assert by_port["clk"].status == CONSTRAINED


# ── 4. PST voltage modeling, DVFS level-shifter check & UPF-039 ──────────────

def test_pst_voltage_dvfs_detects_level_shifter_direction_mismatch():
    base = """
        upf_version 3.0
        set_design_top soc
        create_supply_port vdd_dvfs -direction in
        create_supply_port vdd_fixed -direction in
        create_supply_port vss -direction in
        create_supply_net vdd_dvfs -resolve port
        create_supply_net vdd_fixed -resolve port
        create_supply_net vss -resolve port
        connect_supply_net vdd_dvfs -ports vdd_dvfs
        connect_supply_net vdd_fixed -ports vdd_fixed
        connect_supply_net vss -ports vss
        create_power_domain PD_DVFS -elements {u_dvfs}
        set_domain_supply_net PD_DVFS -primary_power_net vdd_dvfs -primary_ground_net vss
        create_power_domain PD_FIXED -elements {u_fixed}
        set_domain_supply_net PD_FIXED -primary_power_net vdd_fixed -primary_ground_net vss
        add_port_state vdd_dvfs -state {LOW 0.8} -state {TURBO 1.2}
        add_port_state vdd_fixed -state {NOM 1.0}
        add_port_state vss -state {ON 0.0}
        create_pst pst_dvfs -supplies {vdd_dvfs vdd_fixed vss}
        add_pst_state S_LOW   -pst pst_dvfs -state {vdd_dvfs LOW vdd_fixed NOM vss ON}
        add_pst_state S_TURBO -pst pst_dvfs -state {vdd_dvfs TURBO vdd_fixed NOM vss ON}
        add_state_transition S_LOW -next_state S_TURBO
    """
    bad_upf = base + "\nset_level_shifter ls_bad -domain PD_DVFS -rule low_to_high -location parent\n"
    res_bad = _validate(bad_upf)
    assert any(f.rule == "UPF-062" for f in res_bad.check.findings)
    assert any(ev["type"] == "voltage_transition" for ev in res_bad.pst.cross_state_events)
    assert res_bad.pst.supply_voltages["vdd_dvfs"] == {"LOW": 0.8, "TURBO": 1.2}

    good_upf = base + "\nset_level_shifter ls_ok -domain PD_DVFS -rule both -location parent\n"
    res_good = _validate(good_upf)
    assert not any(f.rule == "UPF-062" for f in res_good.check.findings)


def test_upf039_catches_custom_state_names():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd -direction in
        create_supply_net vdd -resolve port
        create_supply_net vdd_sw -resolve net
        connect_supply_net vdd -ports vdd
        create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw -control_port en
        create_power_domain PD -elements {u0}
        set_domain_supply_net PD -primary_power_net vdd_sw
        add_port_state vdd -state {PWR_OFF 0.0} -state {ACTIVE 1.0}
        add_port_state vdd_sw -state {PWR_OFF 0.0} -state {ACTIVE 1.0}
        create_pst pst -supplies {vdd vdd_sw}
        add_pst_state BAD -pst pst -state {vdd PWR_OFF vdd_sw ACTIVE}
    """
    res = _validate(upf)
    assert any(f.rule == "UPF-039" for f in res.check.findings)


# ── 5. Content-aware strategy diff, supply fields, & support boundary ────────

def test_diff_detects_in_place_strategy_parameter_edits():
    upf_a = """
        upf_version 3.0
        set_design_top top
        create_power_domain PD -elements {u0}
        set_isolation iso -domain PD -clamp_value 0 -isolation_signal iso_en
        set_repeater rep -domain PD -elements {u0} -repeater_supply vdd
    """
    upf_b = """
        # shifted line
        upf_version 3.0
        set_design_top top
        create_power_domain PD -elements {u0}
        set_isolation iso -domain PD -clamp_value 1 -isolation_signal iso_en
        set_repeater rep -domain PD -elements {u0 u1} -repeater_supply vdd
    """
    m_a = build_model(preprocess(upf_a, file="a.upf"))
    m_b = build_model(preprocess(upf_b, file="b.upf"))
    changes = diff_models(m_a, m_b)
    assert any(c.kind == "MODIFY" and c.what == "strategy" and c.name == "isolation:PD"
               and "clamp_value" in c.detail for c in changes)
    assert any(c.kind == "MODIFY" and c.what == "strategy" and c.name == "repeater:PD"
               and "elements" in c.detail for c in changes)


def test_supply_resolve_domain_retained_and_support_boundary_accurate():
    upf = """
        upf_version 3.0
        set_design_top top
        create_supply_port vdd -direction in -domain PD
        create_supply_net vdd -resolve port -domain PD
        create_power_domain PD -elements {u0}
    """
    model = build_model(preprocess(upf, file="t.upf"))
    assert model.supply_nets["vdd"].resolve == "port"
    assert model.supply_nets["vdd"].domain == "PD"
    assert model.supply_ports["vdd"].domain == "PD"

    sb_no_net = compute_support_boundary(model)
    assert sb_no_net.statuses[NETLIST_REQUIRED] == 1
    assert "v1 does not provide" not in " ".join(sb_no_net.notes)

    model.design = DesignContext()
    sb_with_net = compute_support_boundary(model)
    assert sb_with_net.statuses[NETLIST_REQUIRED] == 0
    assert sb_with_net.statuses[VALIDATED] >= 2
