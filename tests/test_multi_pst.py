"""Multi-PST analysis - every power-state table is covered, not just the first.

``PstAnalysis`` keeps its legacy single-table fields (first declared PST) while
``pst_names`` / ``per_pst`` and the aggregate state lists expose all tables.
"""

from upf_insight.engine.pst.analyzer import analyze_pst
from upf_insight.model.builder import build_model
from upf_insight.preprocess.upf_preprocess import preprocess

_HEADER = """upf_version 3.0
set_design_top top
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
connect_supply_net vdd -ports vdd
create_supply_port vss -direction in
create_supply_net vss -resolve port
connect_supply_net vss -ports vss
add_port_state vdd -state {ON 1.0}
add_port_state vss -state {ON 0.0}
"""


def _analyze(text: str):
    return analyze_pst(build_model(preprocess(text, file="t.upf")))


def test_single_pst_legacy_fields_unchanged():
    analysis = _analyze(_HEADER + """
create_pst pst_only -supplies {vdd vss}
add_pst_state s_on  -pst pst_only -state {vdd ON vss ON}
add_pst_state s_off -pst pst_only -state {vdd ON vss ON}
add_state_transition s_off -next_state s_on
""")
    # Legacy single-table fields.
    assert analysis.pst_name == "pst_only"
    assert analysis.state_count == 2
    assert analysis.transitions == [("s_off", "s_on")]
    assert analysis.coverage_note == "All declared states are used by the PST."
    # New all-table fields.
    assert analysis.pst_names == ["pst_only"]
    assert len(analysis.per_pst) == 1
    entry = analysis.per_pst[0]
    assert entry["name"] == "pst_only"
    assert entry["state_count"] == 2
    assert entry["used_supply_states"] == ["ON"]
    assert entry["unused_states"] == []
    assert entry["undeclared_states"] == []
    assert entry["transitions"] == [["s_off", "s_on"]]
    assert entry["coverage_note"] == analysis.coverage_note
    # Aggregates equal the single table's values.
    assert analysis.used_supply_states == ["ON"]
    assert analysis.unused_states == []
    assert analysis.undeclared_states == []
    # Serialized form carries the new fields too.
    dumped = analysis.to_dict()
    assert dumped["pst_names"] == ["pst_only"]
    assert dumped["per_pst"][0]["name"] == "pst_only"


def test_two_psts_all_tables_listed_and_first_declared_is_legacy():
    analysis = _analyze(_HEADER + """
create_pst pst_zeta -supplies {vdd vss}
add_pst_state z_on  -pst pst_zeta -state {vdd ON vss ON}
add_pst_state z_off -pst pst_zeta -state {vdd ON vss ON}
add_state_transition z_off -next_state z_on
create_pst pst_alpha -supplies {vdd vss}
add_pst_state a_on -pst pst_alpha -state {vdd ON vss ON}
""")
    # Every table is exposed, deterministically sorted by name.
    assert analysis.pst_names == ["pst_alpha", "pst_zeta"]
    assert [e["name"] for e in analysis.per_pst] == ["pst_alpha", "pst_zeta"]
    assert [e["state_count"] for e in analysis.per_pst] == [1, 2]
    # Legacy fields stay on the FIRST declared table (pst_zeta), not the
    # alphabetically first one.
    assert analysis.pst_name == "pst_zeta"
    assert analysis.state_count == 2
    assert analysis.transitions == [("z_off", "z_on")]
    assert analysis.per_pst[1]["transitions"] == [["z_off", "z_on"]]
    assert analysis.per_pst[0]["transitions"] == []
    # Aggregate note names every table.
    assert analysis.coverage_note.startswith("2 PSTs")
    assert "pst_alpha" in analysis.coverage_note
    assert "pst_zeta" in analysis.coverage_note


def test_undeclared_state_in_second_pst_is_aggregated():
    analysis = _analyze(_HEADER + """
create_pst pst_a -supplies {vdd vss}
add_pst_state a_on -pst pst_a -state {vdd ON vss ON}
create_pst pst_b -supplies {vdd vss}
add_pst_state b_off -pst pst_b -state {vdd OFF vss ON}
""")
    # OFF is declared nowhere and is used only by the second table.
    assert analysis.per_pst[0]["undeclared_states"] == []
    assert analysis.per_pst[1]["undeclared_states"] == ["OFF"]
    assert analysis.undeclared_states == ["OFF"]
    assert "1 undeclared state(s) referenced" in analysis.coverage_note


def test_unused_declared_state_in_second_pst_is_aggregated():
    analysis = _analyze(_HEADER.replace(
        "add_port_state vdd -state {ON 1.0}",
        "add_port_state vdd -state {ON 1.0}\nadd_port_state vdd -state {RET 0.8}",
    ) + """
create_pst pst_a -supplies {vdd vss}
add_pst_state a_on -pst pst_a -state {vdd ON vss ON}
create_pst pst_b -supplies {vdd vss}
add_pst_state b_on -pst pst_b -state {vdd ON vss ON}
""")
    # RET is declared but no table ever uses it.
    assert analysis.declared_supply_states == ["ON", "RET"]
    assert "RET" in analysis.per_pst[1]["unused_states"]
    assert analysis.unused_states == ["RET"]
    assert "1 declared state(s) never used" in analysis.coverage_note


def test_zero_psts_keeps_no_pst_note():
    analysis = _analyze(_HEADER)
    assert analysis.pst_name is None
    assert analysis.state_count == 0
    assert analysis.transitions == []
    assert analysis.coverage_note == (
        "No PST found; power-state coverage cannot be verified.")
    assert analysis.pst_names == []
    assert analysis.per_pst == []
    assert analysis.declared_supply_states == ["ON"]
