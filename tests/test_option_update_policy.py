"""-update merge semantics, per object family.

IEEE 1801's ``-update`` asks a command to modify an object that already
exists. The builder's policy (documented in ``builder.py``):

* existing object -> merged in place, no duplicate, no UPF-013, first
  declaration's provenance kept;
* missing object -> the declaration is created (upsert), never dropped;
* only options present on the update command are applied: scalars latest,
  lists unioned in order, dicts key-wise, flags set-only.

Without ``-update`` a re-declaration keeps its historical behavior, including
the duplicate-definition report; that is pinned here too so the merge policy
cannot silently change plain redeclarations.
"""

from __future__ import annotations

from upf_insight.engine.engine import validate_records
from upf_insight.model.builder import build_model
from upf_insight.model.option_contract import (
    ACCEPTED_UNMODELED,
    OPTION_SUPPORT,
)
from upf_insight.preprocess.upf_preprocess import preprocess


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


def _codes(text: str):
    return {f.rule for f in
            validate_records(preprocess(text, file="t.upf")).check.findings}


# ── The policy itself: no residual, upsert, provenance, determinism ─────────

def test_no_update_pair_is_accepted_unmodeled():
    residual = sorted(
        (cmd, opt) for (cmd, opt), status in OPTION_SUPPORT.items()
        if opt == "-update" and status == ACCEPTED_UNMODELED)
    assert residual == []


def test_update_on_missing_object_creates_it():
    """Documented behavior: nothing to merge -> plain declaration."""
    model = _model(
        "create_supply_net vdd -update -resolve net\n"
        "create_power_domain PD -update -elements {u1}\n"
        "set_isolation iso -domain PD -update -clamp_value 1\n")
    assert model.supply_nets["vdd"].resolve == "net"
    assert model.domains["PD"].elements == ["u1"]
    assert len(model.isolation) == 1
    assert model.isolation[0].clamp_value == "1"
    assert model.definitions["vdd"]["kind"] == "net"


def test_update_keeps_first_declaration_provenance():
    model = _model(
        "create_supply_net vdd\n"
        "create_supply_net vdd -update -direction out\n")
    assert model.supply_nets["vdd"].declared_line == 1
    assert model.supply_nets["vdd"].direction == "out"


def test_update_is_deterministic():
    text = ("create_power_domain PD -elements {b a}\n"
            "create_power_domain PD -update -elements {c a}\n"
            "set_isolation iso -domain PD -elements {x y}\n"
            "set_isolation iso2 -domain PD -update -elements {z y}\n"
            "create_pst p -supplies {n2 n1}\n"
            "create_pst p -update -supplies {n3 n1}\n")
    assert _model(text).to_dict() == _model(text).to_dict()


# ── Without -update nothing changes: redeclaration is still a duplicate ────

def test_plain_redeclaration_still_reports_duplicate_definitions():
    model = _model(
        "create_power_domain PD\n"
        "create_power_domain PD\n"
        "create_supply_net vdd\n"
        "create_supply_net vdd\n")
    kinds = {(d["kind"], d["name"]) for d in model.duplicate_definitions}
    assert ("domain", "PD") in kinds
    assert ("net", "vdd") in kinds


def test_plain_redeclaration_still_fires_upf013():
    assert "UPF-013" in _codes(
        "upf_version 3.0\n"
        "create_power_domain PD\n"
        "create_power_domain PD\n")


def test_update_redeclaration_fires_no_upf013():
    assert "UPF-013" not in _codes(
        "upf_version 3.0\n"
        "create_power_domain PD\n"
        "create_power_domain PD -update\n"
        "create_supply_net vdd\n"
        "create_supply_net vdd -update\n")


def test_update_usage_produces_no_unsupported_option_note():
    result = validate_records(preprocess(
        "upf_version 3.0\n"
        "create_power_domain PD\n"
        "create_power_domain PD -update\n"
        "create_supply_net vdd -update\n"
        "set_isolation iso -domain PD -update\n", file="t.upf"))
    assert result.check.model.unmodeled_options == []
    assert result.support.statuses["UNSUPPORTED"] == 0
    assert "accepted-but-unmodeled" not in " ".join(result.support.notes)


# ── Supply net ─────────────────────────────────────────────────────────────

def test_supply_net_update_merges_attributes():
    model = _model(
        "create_supply_net vdd -resolve port -direction in\n"
        "create_supply_net vdd -update -direction out -exclude\n")
    net = model.supply_nets["vdd"]
    assert net.resolve == "port"        # not restated -> kept
    assert net.direction == "out"       # restated -> latest wins
    assert net.exclude is True         # flag -> set-only
    assert len(model.supply_nets) == 1
    assert model.duplicate_definitions == []


def test_supply_net_update_keeps_connections():
    model = _model(
        "create_supply_net vdd\n"
        "connect_supply_net vdd -ports {p1 p2}\n"
        "create_supply_net vdd -update\n")
    assert model.supply_nets["vdd"].connected_to == ["p1", "p2"]


def test_supply_net_update_resolves_the_existing_object_from_a_child_scope():
    model = _model(
        "create_supply_net vdd\n"
        "set_scope child\n"
        "create_supply_net vdd -update -resolve net\n")
    assert len(model.supply_nets) == 1
    assert model.supply_nets["vdd"].resolve == "net"
    assert model.supply_nets["vdd"].scope == "."


# ── Supply port / supply set / switch ──────────────────────────────────────

def test_supply_port_update_merges_direction_and_domain():
    model = _model(
        "create_supply_port vdd -direction in\n"
        "create_supply_port vdd -update -domain PD\n")
    port = model.supply_ports["vdd"]
    assert port.direction == "in"      # default "inout" never overwrites
    assert port.domain == "PD"
    assert len(model.supply_ports) == 1
    assert model.duplicate_definitions == []


def test_supply_set_update_merges_functions():
    model = _model(
        "create_supply_set SS -power VDD\n"
        "create_supply_set SS -update -ground VSS\n")
    assert model.supply_sets["SS"].functions == {"power": "VDD",
                                                 "ground": "VSS"}
    assert len(model.supply_sets) == 1
    assert model.duplicate_definitions == []


def test_switch_update_merges_fields():
    model = _model(
        "create_power_domain PD\n"
        "create_supply_net vdd\n"
        "create_supply_net vdd_sw\n"
        "create_power_switch sw -input_supply vdd -output_supply vdd_sw "
        "-control_port en\n"
        "create_power_switch sw -update -control_port en2 -domain PD\n")
    switch = model.switches["sw"]
    assert switch.input_supply == "vdd"
    assert switch.output_supply == "vdd_sw"
    assert switch.control_port == "en2"
    assert switch.domain == "PD"
    assert len(model.switches) == 1
    assert model.duplicate_definitions == []


# ── Power domain ───────────────────────────────────────────────────────────

def test_domain_update_unions_elements_and_supplies():
    model = _model(
        "create_power_domain PD -elements {u1 u2} -primary_supply_set SS1\n"
        "create_power_domain PD -update -elements {u2 u3} "
        "-supply {ground VSS} -include_scope\n")
    dom = model.domains["PD"]
    assert dom.elements == ["u1", "u2", "u3"]
    assert dom.primary_supply_sets == {"primary": "SS1", "ground": "VSS"}
    assert dom.include_scope is True
    assert len(model.domains) == 1
    assert model.duplicate_definitions == []


def test_domain_update_resolves_the_existing_domain_from_a_child_scope():
    model = _model(
        "create_power_domain PD -elements {a}\n"
        "set_scope child\n"
        "create_power_domain PD -update -elements {b}\n")
    assert len(model.domains) == 1
    assert model.domains["PD"].elements == ["a", "b"]


# ── Isolation / level shifter / retention / repeater strategies ────────────

def test_isolation_update_merges_the_matching_strategy():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation ISO -domain PD -elements {a} -clamp_value 0 "
        "-isolation_supply VDD\n"
        "set_isolation ISO2 -domain PD -update -elements {b} -clamp_value 1\n")
    assert len(model.isolation) == 1
    iso = model.isolation[0]
    assert iso.elements == ["a", "b"]
    assert iso.clamp_value == "1"
    assert iso.isolation_supply == "VDD"   # untouched by the update
    assert iso.location == "self"          # default never overwrites


def test_isolation_update_on_another_domain_appends():
    model = _model(
        "create_power_domain PD1\n"
        "create_power_domain PD2\n"
        "set_isolation ISO -domain PD1\n"
        "set_isolation ISO2 -domain PD2 -update\n")
    assert len(model.isolation) == 2


def test_named_isolation_update_targets_the_named_strategy():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation ISO_A -domain PD -name a -clamp_value 0\n"
        "set_isolation ISO_B -domain PD -name b -clamp_value 1\n"
        "set_isolation ISO_C -domain PD -name a -update -source\n")
    assert len(model.isolation) == 2
    by_name = {s.name: s for s in model.isolation}
    assert by_name["a"].source is True
    assert by_name["b"].source is False


def test_isolation_update_flags_are_set_only():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation ISO -domain PD -no_isolation\n"
        "set_isolation ISO2 -domain PD -update -source\n")
    iso = model.isolation[0]
    assert iso.no_isolation is True  # an update cannot clear a flag
    assert iso.source is True


def test_level_shifter_update_merges_threshold_and_elements():
    model = _model(
        "create_power_domain PD\n"
        "set_level_shifter LS -domain PD -elements {a} -threshold 0.8\n"
        "set_level_shifter LS2 -domain PD -update -elements {b} -rule both\n")
    assert len(model.level_shifters) == 1
    ls = model.level_shifters[0]
    assert ls.elements == ["a", "b"]
    assert ls.threshold == 0.8
    assert ls.rule == "both"


def test_retention_update_merges_supply_and_signals():
    model = _model(
        "create_power_domain PD\n"
        "set_retention RET -domain PD -elements {r1} -retention_power_net VDD\n"
        "set_retention RET2 -domain PD -update -elements {r2} "
        "-restore_signal {rst low}\n")
    assert len(model.retentions) == 1
    ret = model.retentions[0]
    assert ret.elements == ["r1", "r2"]
    assert ret.retention_supply == "VDD"
    assert ret.restore_signal == "{rst low}"
    assert ret.restore_signal_name == "rst"
    assert ret.restore_signal_sense == "low"


def test_repeater_update_merges_signal_and_supply():
    model = _model(
        "create_power_domain PD\n"
        "set_repeater REP -domain PD -elements {a} -repeater_supply VDD\n"
        "set_repeater REP2 -domain PD -update -elements {b} "
        "-repeater_signal ren -inverted\n")
    assert len(model.repeaters) == 1
    rep = model.repeaters[0]
    assert rep.elements == ["a", "b"]
    assert rep.repeater_supply == "VDD"
    assert rep.signal == "ren"
    assert rep.inverted is True


# ── Control maps ──────────────────────────────────────────────────────────

def test_control_update_merges_the_domain_record():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation iso -domain PD\n"
        "set_isolation_control -domain PD -isolation_signal en1 "
        "-location self\n"
        "set_isolation_control -domain PD -isolation_signal en2 -update\n")
    assert len(model.isolation_controls) == 1
    ctl = model.isolation_controls["PD"]
    assert ctl["signal"] == "en2"
    assert ctl["location"] == "self"   # not restated -> kept
    assert model.isolation[0].control_signal == "en2"


# ── Port state / PST rows ─────────────────────────────────────────────────

def test_port_state_update_updates_the_matching_record():
    model = _model(
        "create_supply_net vdd\n"
        "add_port_state vdd -state {ON 1.0}\n"
        "add_port_state vdd -state {ON 0.8} -update\n")
    assert len(model.supply_states) == 1
    assert model.supply_states[0].voltage == 0.8


def test_port_state_without_update_appends_a_second_record():
    model = _model(
        "create_supply_net vdd\n"
        "add_port_state vdd -state {ON 1.0}\n"
        "add_port_state vdd -state {ON 0.8}\n")
    assert len(model.supply_states) == 2


def test_pst_row_update_merges_states_and_flags():
    model = _model(
        "create_pst pst -supplies {vdd vss}\n"
        "add_pst_state ON -pst pst -state {vdd ON vss ON}\n"
        "add_pst_state ON -pst pst -update "
        "-state {vdd OFF vss ON} -is_directed\n")
    pst = model.psts["pst"]
    assert len(pst.states) == 1
    row = pst.states[0]
    assert row.supply_states == {"vdd": "OFF", "vss": "ON"}
    assert row.is_directed is True
    assert row.is_complete is False


def test_pst_row_without_update_appends_a_second_row():
    model = _model(
        "create_pst pst -supplies {vdd}\n"
        "add_pst_state ON -pst pst -state {vdd ON}\n"
        "add_pst_state ON -pst pst -state {vdd OFF}\n")
    assert len(model.psts["pst"].states) == 2


def test_create_pst_update_extends_supplies_and_keeps_rows():
    model = _model(
        "create_pst pst -supplies {vdd}\n"
        "add_pst_state ON -pst pst -state {vdd ON}\n"
        "create_pst pst -update -supplies {vdd vss}\n")
    pst = model.psts["pst"]
    assert pst.supply_list == ["vdd", "vss"]
    assert len(pst.states) == 1
    assert model.duplicate_definitions == []


# ── Library mappings ─────────────────────────────────────────────────────

def test_mapping_update_merges_the_matching_record():
    model = _model(
        "map_isolation_cell MAP -domain PD -lib_cells {A} -elements {u1}\n"
        "map_isolation_cell MAP -domain PD -update -lib_cells {B} "
        "-elements {u2}\n")
    assert len(model.library_mappings) == 1
    rec = model.library_mappings[0]
    assert rec["lib_cells"] == ["A", "B"]
    assert rec["elements"] == ["u1", "u2"]
    assert rec["line"] == 1  # provenance stays at the first declaration


def test_mapping_update_does_not_cross_commands_or_domains():
    model = _model(
        "map_isolation_cell MAP -domain PD1 -lib_cells {A}\n"
        "map_level_shifter_cell MAP -domain PD1 -update -lib_cells {B}\n"
        "map_isolation_cell MAP -domain PD2 -update -lib_cells {C}\n")
    assert len(model.library_mappings) == 3


# ── Equivalences / hierarchy events / port attributes / load events ───────

def test_equivalent_update_grows_the_overlapping_group():
    model = _model(
        "set_equivalent -nets {a b}\n"
        "set_equivalent -nets {b c} -update\n")
    assert model.equivalences == [{"names": ["a", "b", "c"], "line": 1}]


def test_promote_update_does_not_record_a_second_event():
    model = _model(
        "upf_promote -net vdd\n"
        "upf_promote -net vdd -update\n")
    assert len(model.hierarchy_events) == 1


def test_port_attributes_update_merges_the_matching_record():
    model = _model(
        "set_port_attributes p1 -attribute {always_on true}\n"
        "set_port_attributes p1 -attribute {clamp 1} -update\n")
    assert model.port_attributes["p1"] == ["{always_on true}", "{clamp 1}"]
    assert len(model.port_attribute_records) == 1
    assert model.port_attribute_records[0]["attribute"] == "{clamp 1}"


def test_load_upf_update_is_carried_on_the_event():
    model = _model(
        "load_upf child.upf -scope s\n"
        "load_upf child.upf -scope s -update\n")
    assert "update" not in model.load_upf_events[0]
    assert model.load_upf_events[1]["update"] is True


def test_load_upf_update_repoints_the_supply_map():
    model = _model(
        "load_upf child.upf -scope s -supply {vdd parent_vdd}\n"
        "load_upf child.upf -scope s -supply {vdd parent_vdd2} -update\n")
    assert len(model.supply_maps) == 1
    assert model.supply_maps[0]["parent"] == "parent_vdd2"
    assert model.supply_maps[0]["line"] == 1


# ── Inherent updaters: -update changes nothing further ────────────────────

def test_update_supply_net_and_set_accept_the_flag():
    model = _model(
        "create_supply_net vdd -resolve port\n"
        "update_supply_net vdd -resolve net -update\n"
        "create_supply_set SS -power VDD\n"
        "update_supply_set SS -ground VSS -update\n")
    assert model.supply_nets["vdd"].resolve == "net"
    assert model.supply_sets["SS"].functions == {"power": "VDD",
                                                 "ground": "VSS"}
    assert model.duplicate_definitions == []


def test_set_domain_supply_net_update_merges_roles():
    model = _model(
        "create_power_domain PD\n"
        "set_domain_supply_net PD -primary_power_net VDD\n"
        "set_domain_supply_net PD -primary_ground_net VSS -update\n")
    assert model.domains["PD"].primary_supply_sets == {
        "primary_power_net": "VDD",
        "primary_ground_net": "VSS",
    }
