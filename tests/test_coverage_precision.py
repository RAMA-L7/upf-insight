"""Precision tests for structural coverage gaps.

A missing level-shifter strategy is only a PROVEN coverage gap when the
design carries evidence that a level shift is needed - a known signal
crossing (netlist) or two interacting domains with different declared
voltages. Without such evidence it is an advisory ``unverified`` item:

    "unverified - no crossing evidence"

and it must never lower ``domain_coverage``. The ratio is defined as

    domain_coverage = |{d : d has no PROVEN gap}| / |{d}|

so unverified items enter neither the numerator nor the denominator.
"""

import json

from upf_insight.engine.coverage.coverage import (
    KIND_LS_CROSSING,
    KIND_LS_NO_CROSSING,
    KIND_LS_VOLTAGE,
    UNVERIFIED_LS_NO_CROSSING,
    analyze_coverage,
)
from upf_insight.engine.design.design_context import DesignContext
from upf_insight.model.builder import build_model
from upf_insight.preprocess.upf_preprocess import preprocess

# TOP owns the unswitched rail; PD_SW is powered through a switch. Both
# domains own one instance so a netlist can express real crossings.
_HEADER = """upf_version 3.0
set_design_top top
create_supply_port vdd -direction in
create_supply_port vss -direction in
create_supply_net vdd -resolve port
create_supply_net vss -resolve port
connect_supply_net vdd -ports vdd
connect_supply_net vss -ports vss
create_supply_net vdd_sw
create_power_switch sw -input_supply_port vdd -output_supply_port {vout vdd_sw} \\
    -control_port en -on_state {on vdd {en}}
create_power_domain PD_TOP -elements {u_top}
set_domain_supply_net PD_TOP -primary_power_net vdd -primary_ground_net vss
create_power_domain PD_SW -elements {u_sw}
set_domain_supply_net PD_SW -primary_power_net vdd_sw -primary_ground_net vss
"""

# Isolation is present so LS tests observe only the level-shifter decision.
_ISOLATED = "set_isolation iso_sw -domain PD_SW -clamp_value 0\n"

_CROSSING_DESIGN = {
    "instances": {"u_sw": {"module": "sw_block"},
                  "u_top": {"module": "top_block"}},
    "signals": {"data": {"driver": "u_sw", "receivers": ["u_top"]}},
}

_NO_CROSSING_DESIGN = {
    "instances": {"u_sw": {"module": "sw_block"},
                  "u_top": {"module": "top_block"}},
    "signals": {"internal": {"driver": "u_sw", "receivers": ["u_sw"]}},
}


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


def _coverage(text: str, design=None):
    model = _model(text)
    if design is not None:
        model.design = DesignContext.from_dict(design)
    return analyze_coverage(model)


def _domain(result, name):
    return next(d for d in result.domains if d.domain == name)


# ── unverified vs proven ────────────────────────────────────────────────────

def test_no_netlist_switchable_domain_is_unverified_not_a_gap():
    result = _coverage(_HEADER + _ISOLATED)
    dom = _domain(result, "PD_SW")

    assert dom.domain_type == "switchable"
    assert dom.gaps == []
    assert dom.unverified == [UNVERIFIED_LS_NO_CROSSING]
    assert dom.unverified_kinds == [KIND_LS_NO_CROSSING]
    assert dom.covered is True
    # The phantom LS gap no longer lowers the ratio.
    assert result.domain_coverage == 1.0
    assert result.gap_kind_breakdown["unverified"][KIND_LS_NO_CROSSING] == 1
    assert result.gap_kind_breakdown["proven"][KIND_LS_CROSSING] == 0
    assert result.gap_kind_breakdown["proven"][KIND_LS_VOLTAGE] == 0


def test_netlist_without_crossing_stays_unverified():
    result = _coverage(_HEADER + _ISOLATED, _NO_CROSSING_DESIGN)
    dom = _domain(result, "PD_SW")

    assert dom.gaps == []
    assert dom.unverified == [UNVERIFIED_LS_NO_CROSSING]
    assert result.domain_coverage == 1.0


def test_netlist_crossing_makes_ls_gap_proven():
    result = _coverage(_HEADER + _ISOLATED, _CROSSING_DESIGN)
    dom = _domain(result, "PD_SW")

    assert dom.crossings == ["PD_TOP"]
    assert dom.gaps == ["switchable but no level-shifter strategy"]
    assert dom.gap_kinds == [KIND_LS_CROSSING]
    assert dom.unverified == []
    assert dom.covered is False
    assert result.domain_coverage == 0.5


def test_engine_netlist_path_uses_crossing_evidence(tmp_path):
    from upf_insight.engine.engine import validate

    upf = tmp_path / "block.upf"
    upf.write_text(_HEADER + _ISOLATED, encoding="utf-8")
    netlist = tmp_path / "design.json"
    netlist.write_text(json.dumps(_CROSSING_DESIGN), encoding="utf-8")

    result = validate([str(upf)], netlist=str(netlist))
    dom = _domain(result.coverage, "PD_SW")
    assert dom.gap_kinds == [KIND_LS_CROSSING]
    assert result.coverage.domain_coverage == 0.5


def test_scoped_netlist_crossing_is_proven():
    design = {
        "scoped_instances": {"soc/u_sw": {"module": "sw_block"},
                             "soc/u_top": {"module": "top_block"}},
        "scoped_signals": {
            "soc": {"data": {"driver": "u_sw", "receivers": ["u_top"]}},
        },
    }
    result = _coverage(_HEADER + _ISOLATED, design)
    dom = _domain(result, "PD_SW")
    assert dom.gap_kinds == [KIND_LS_CROSSING]
    assert result.domain_coverage == 0.5


def test_voltage_difference_makes_ls_gap_proven():
    text = (_HEADER + _ISOLATED
            + "add_port_state vdd -state {ON 1.1}\n"
              "add_port_state vdd_sw -state {ON 0.9}\n")
    result = _coverage(text)
    dom = _domain(result, "PD_SW")

    assert dom.declared_voltage == 0.9
    assert _domain(result, "PD_TOP").declared_voltage == 1.1
    assert dom.gaps == ["switchable but no level-shifter strategy"]
    assert dom.gap_kinds == [KIND_LS_VOLTAGE]
    assert dom.unverified == []
    assert result.domain_coverage == 0.5


def test_equal_voltages_keep_ls_gap_unverified():
    text = (_HEADER + _ISOLATED
            + "add_port_state vdd -state {ON 1.1}\n"
              "add_port_state vdd_sw -state {ON 1.1}\n")
    result = _coverage(text)
    dom = _domain(result, "PD_SW")

    assert dom.declared_voltage == 1.1
    assert dom.gaps == []
    assert dom.unverified == [UNVERIFIED_LS_NO_CROSSING]
    assert result.domain_coverage == 1.0


def test_voltage_resolved_from_switch_output_port_path():
    text = (_HEADER + _ISOLATED
            + "add_port_state vdd -state {ON 1.1}\n"
              "add_port_state sw/vout -state {ON 0.9}\n")
    result = _coverage(text)
    dom = _domain(result, "PD_SW")

    assert dom.declared_voltage == 0.9
    assert dom.gap_kinds == [KIND_LS_VOLTAGE]


def test_level_shifter_strategy_closes_the_gap():
    text = (_HEADER + _ISOLATED
            + "set_level_shifter ls_sw -domain PD_SW -applies_to inputs "
              "-rule low_to_high\n")
    result = _coverage(text, _CROSSING_DESIGN)
    dom = _domain(result, "PD_SW")

    assert dom.has_level_shifter is True
    assert dom.gaps == []
    assert dom.unverified == []
    assert result.domain_coverage == 1.0


def test_always_on_domains_never_create_ls_gaps():
    text = _HEADER + _ISOLATED + """
create_power_domain PD_AO2 -elements {u_ao2}
set_domain_supply_net PD_AO2 -primary_power_net vdd -primary_ground_net vss
"""
    design = {
        "instances": {"u_top": {"module": "top_block"},
                      "u_ao2": {"module": "ao_block"},
                      "u_sw": {"module": "sw_block"}},
        "signals": {"data": {"driver": "u_top", "receivers": ["u_ao2"]}},
    }
    result = _coverage(text, design)
    for name in ("PD_TOP", "PD_AO2"):
        dom = _domain(result, name)
        assert dom.domain_type == "always_on"
        assert dom.gaps == []
        assert dom.unverified == []


# ── backward compatibility ─────────────────────────────────────────────────

def test_legacy_fields_and_isolation_gap_are_preserved():
    result = _coverage(_HEADER)  # no isolation strategy
    dom = _domain(result, "PD_SW")

    assert dom.is_switchable is True
    assert "switchable but no isolation strategy" in dom.gaps
    assert dom.covered is False
    assert result.domain_coverage == 0.5

    legacy_domain_keys = {
        "domain", "has_primary_supply", "is_switchable", "has_isolation",
        "has_retention", "has_level_shifter", "has_repeater", "covered",
        "gaps",
    }
    assert legacy_domain_keys <= set(dom.to_dict())
    legacy_result_keys = {
        "domains", "referenced_supplies", "declared_supplies",
        "unreferenced_supplies", "domain_coverage", "supply_coverage",
    }
    assert legacy_result_keys <= set(result.to_dict())


# ── determinism ────────────────────────────────────────────────────────────

def test_output_is_deterministic():
    text = (_HEADER + _ISOLATED
            + "add_port_state vdd -state {ON 1.1}\n"
              "add_port_state vdd_sw -state {ON 0.9}\n")
    first = json.dumps(_coverage(text, _CROSSING_DESIGN).to_dict(),
                       sort_keys=True)
    second = json.dumps(_coverage(text, _CROSSING_DESIGN).to_dict(),
                        sort_keys=True)
    assert first == second

    model = _model(text)
    model.design = DesignContext.from_dict(_CROSSING_DESIGN)
    assert (json.dumps(analyze_coverage(model).to_dict(), sort_keys=True)
            == json.dumps(analyze_coverage(model).to_dict(), sort_keys=True))
