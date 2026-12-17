"""PST scoped identity - same-named tables in different scopes stay distinct.

``PowerIntentModel.psts`` is keyed by ``scope_key(name, scope)``: the bare
name in the flat scope, ``<scope>/<name>`` elsewhere. In a composed design the
three AnyCore blocks each declare ``Core_OOO_PST``; a bare-name dict silently
kept only the last one. These tests pin the scoped identity, the scope-aware
``add_pst_state``/``add_state_transition`` target resolution, flat-output
compatibility, aggregation across same-named tables, and determinism.
"""

from __future__ import annotations

import json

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


def _build(*texts: str):
    """Build one model from several files, in load order."""
    records = []
    for i, text in enumerate(texts):
        records.extend(preprocess(text, file=f"file{i}.upf"))
    return build_model(records)


def _two_scoped_tables():
    return _build(
        _HEADER,
        """
set_scope core_a
create_pst PST -supplies {vdd vss}
add_pst_state a_on  -pst PST -state {vdd ON vss ON}
add_pst_state a_off -pst PST -state {vdd ON vss ON}
add_state_transition a_off -next_state a_on
""",
        """
set_scope core_b
create_pst PST -supplies {vdd vss}
add_pst_state b_on  -pst PST -state {vdd ON vss ON}
add_pst_state b_off -pst PST -state {vdd ON vss ON}
add_state_transition b_on -next_state b_off
""",
    )


# ── 1. Same-named tables in two scopes remain two objects ──────────────────

def test_same_named_psts_in_two_scopes_stay_distinct():
    model = _two_scoped_tables()
    assert sorted(model.psts) == ["core_a/PST", "core_b/PST"]
    a, b = model.psts["core_a/PST"], model.psts["core_b/PST"]
    assert (a.name, a.scope) == ("PST", "core_a")
    assert (b.name, b.scope) == ("PST", "core_b")
    # Each table keeps its own rows and transitions.
    assert [s.name for s in a.states] == ["a_on", "a_off"]
    assert [s.name for s in b.states] == ["b_on", "b_off"]
    assert a.transitions == [("a_off", "a_on")]
    assert b.transitions == [("b_on", "b_off")]


# ── 2. add_pst_state resolves by scope, never by an ambiguous bare name ────

def test_add_pst_state_in_child_targets_child_table():
    model = _build(
        _HEADER,
        """
create_pst PST -supplies {vdd vss}
add_pst_state top_on -pst PST -state {vdd ON vss ON}
""",
        """
set_scope child
create_pst PST -supplies {vdd vss}
add_pst_state child_on  -pst PST -state {vdd ON vss ON}
add_pst_state child_off -pst PST -state {vdd ON vss ON}
""",
    )
    assert sorted(model.psts) == ["PST", "child/PST"]
    assert [s.name for s in model.psts["PST"].states] == ["top_on"]
    assert [s.name for s in model.psts["child/PST"].states] == [
        "child_on", "child_off"]


def test_ambiguous_bare_pst_name_is_reported_not_guessed():
    model = _build(
        _HEADER,
        """
set_scope aa
create_pst PST -supplies {vdd vss}
add_pst_state aa_on -pst PST -state {vdd ON vss ON}
""",
        """
set_scope bb
create_pst PST -supplies {vdd vss}
add_pst_state bb_on -pst PST -state {vdd ON vss ON}
""",
        """
add_pst_state loose -pst PST -state {vdd ON vss ON}
""",
    )
    # The ambiguous reference created no third table and appended no row.
    assert sorted(model.psts) == ["aa/PST", "bb/PST"]
    assert [s.name for s in model.psts["aa/PST"].states] == ["aa_on"]
    assert [s.name for s in model.psts["bb/PST"].states] == ["bb_on"]
    issues = [i for i in model.syntax_issues
              if i["rule"] == "SCOPE" and "Ambiguous PST reference" in i["message"]]
    assert len(issues) == 1
    assert "aa/PST" in issues[0]["message"] and "bb/PST" in issues[0]["message"]


# ── 3. Flat single-scope output is unchanged ───────────────────────────────

def test_flat_single_scope_keeps_bare_name_key():
    model = _build(_HEADER + """
create_pst PST -supplies {vdd vss}
add_pst_state ON -pst PST -state {vdd ON vss ON}
""")
    assert list(model.psts) == ["PST"]
    assert model.psts["PST"].scope == "."
    dumped = model.to_dict()["psts"]
    assert list(dumped) == ["PST"]
    assert dumped["PST"]["name"] == "PST"
    assert dumped["PST"]["scope"] == "."


# ── 4. analyze_pst aggregates every same-named table ──────────────────────

def test_analyze_pst_aggregates_same_named_tables():
    model = _two_scoped_tables()
    analysis = analyze_pst(model)
    assert len(model.psts) == 2
    assert analysis.pst_names == ["PST", "PST"]
    assert len(analysis.per_pst) == 2
    assert [e["state_count"] for e in analysis.per_pst] == [2, 2]
    # Legacy single-table view still describes one table, not the aggregate.
    assert analysis.pst_name == "PST"
    assert analysis.state_count == 2
    # Both tables' rows feed the aggregate state inventory.
    assert analysis.used_supply_states == ["ON"]
    assert analysis.coverage_note.startswith("2 PSTs")


def test_analyze_pst_aggregates_states_from_both_tables():
    # The second table alone references OFF; aggregation must see it.
    model = _build(
        _HEADER,
        """
set_scope core_a
create_pst PST -supplies {vdd vss}
add_pst_state a_on -pst PST -state {vdd ON vss ON}
""",
        """
set_scope core_b
create_pst PST -supplies {vdd vss}
add_pst_state b_off -pst PST -state {vdd OFF vss ON}
""",
    )
    analysis = analyze_pst(model)
    assert len(analysis.per_pst) == 2
    assert analysis.per_pst[0]["undeclared_states"] == []
    assert analysis.per_pst[1]["undeclared_states"] == ["OFF"]
    assert analysis.undeclared_states == ["OFF"]


# ── 5. Determinism ─────────────────────────────────────────────────────────

def test_two_runs_are_equal():
    first = _two_scoped_tables()
    second = _two_scoped_tables()
    assert json.dumps(first.to_dict(), sort_keys=True) == \
        json.dumps(second.to_dict(), sort_keys=True)
    assert json.dumps(analyze_pst(first).to_dict(), sort_keys=True) == \
        json.dumps(analyze_pst(second).to_dict(), sort_keys=True)
