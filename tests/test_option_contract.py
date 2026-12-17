"""The option contract: every legal option is classified, modeled options carry
their meaning into the model, and the rest surface as UNSUPPORTED instead of
silent VALIDATED.

``_LEGAL_OPTIONS`` is a grammar table (UPF-002), not a modelling claim. This
suite pins the second half of the contract: an option that is accepted but
never read must be reported honestly by the support boundary when a file uses
it, while options that ARE read must stay modeled, quiet, and reachable on the
model object they belong to.
"""

from __future__ import annotations

import pytest

from upf_insight.engine.engine import validate_records
from upf_insight.engine.trust.support_boundary import compute_support_boundary
from upf_insight.model.builder import _LEGAL_OPTIONS, build_model
from upf_insight.model.option_contract import (
    ACCEPTED_UNMODELED,
    JUSTIFICATION,
    MODELED,
    OPTION_SUPPORT,
    option_status,
)
from upf_insight.preprocess.upf_preprocess import preprocess


def _validate(text: str):
    return validate_records(preprocess(text, file="t.upf"))


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


def _codes(text: str):
    return {f.rule for f in _validate(text).check.findings}


# ── The contract is total and conservative ──────────────────────────────────

def test_every_legal_option_has_an_explicit_classification():
    """No accepted option may rely on the ACCEPTED_UNMODELED default."""
    accepted = {(cmd, opt)
                for cmd, opts in _LEGAL_OPTIONS.items()
                for opt in opts}
    assert set(OPTION_SUPPORT) == accepted


def test_classifications_use_the_contract_vocabulary():
    assert set(OPTION_SUPPORT.values()) <= {MODELED, ACCEPTED_UNMODELED}


def test_unclassified_option_defaults_to_accepted_unmodeled():
    """The default must never claim an option is modeled."""
    assert option_status("create_power_domain", "-not_a_real_option") \
        == ACCEPTED_UNMODELED


def test_every_unmodeled_pair_has_a_justification():
    """Anything still unmodeled must say why, so the gap is documented."""
    unmodeled = {pair for pair, status in OPTION_SUPPORT.items()
                 if status == ACCEPTED_UNMODELED}
    assert set(JUSTIFICATION) == unmodeled
    assert all(JUSTIFICATION.values())


def test_modeled_pairs_carry_no_unmodeled_justification():
    modeled = {pair for pair, status in OPTION_SUPPORT.items()
               if status == MODELED}
    assert not modeled & set(JUSTIFICATION)


# ── create_power_domain ─────────────────────────────────────────────────────

def test_create_power_domain_scope_flags_are_modeled():
    model = _model(
        "create_power_domain PD -include_scope -atomic -scope u_core\n")
    dom = model.domains["PD"]
    assert dom.include_scope is True
    assert dom.atomic is True
    assert dom.element_scope == "u_core"
    assert option_status("create_power_domain", "-include_scope") == MODELED
    assert option_status("create_power_domain", "-atomic") == MODELED
    assert option_status("create_power_domain", "-scope") == MODELED


# ── create_supply_net / connect_supply_net ──────────────────────────────────

def test_create_supply_port_direction_is_modeled():
    """-direction on a supply PORT is stored on SupplyPort."""
    assert option_status("create_supply_port", "-direction") == MODELED
    model = _model("create_supply_port vdd -direction in\n")
    assert model.supply_ports["vdd"].direction == "in"


def test_create_supply_net_direction_is_modeled():
    """The same spelling on a supply NET lands on SupplyNet.direction."""
    assert option_status("create_supply_net", "-direction") == MODELED
    model = _model("create_supply_net vdd -direction in\n")
    assert model.supply_nets["vdd"].direction == "in"


def test_create_supply_net_exclude_is_retained():
    model = _model("create_supply_net vdd -exclude\n")
    assert model.supply_nets["vdd"].exclude is True


def test_create_supply_net_reuse_keeps_the_existing_net():
    """-reuse must not replace an existing net (losing its connections)."""
    model = _model(
        "create_supply_net vdd -resolve port\n"
        "connect_supply_net vdd -ports {p1 p2}\n"
        "create_supply_net vdd -reuse -direction out\n")
    net = model.supply_nets["vdd"]
    assert net.reuse is True
    assert net.direction == "out"
    assert net.resolve == "port"
    assert net.connected_to == ["p1", "p2"]
    assert model.duplicate_definitions == []


def test_create_supply_net_redefinition_without_reuse_is_a_duplicate():
    """-reuse is meaningful: without it a re-declaration is a duplicate."""
    model = _model("create_supply_net vdd\ncreate_supply_net vdd\n")
    assert model.duplicate_definitions


def test_connect_supply_net_resolve_is_modeled():
    model = _model(
        "create_supply_net vdd\n"
        "connect_supply_net vdd -ports {p1} -resolve net\n")
    assert model.supply_nets["vdd"].connect_resolve == "net"


# ── create_power_switch ─────────────────────────────────────────────────────

def test_create_power_switch_domain_is_modeled():
    model = _model(
        "create_supply_net vdd\n"
        "create_supply_net vdd_sw\n"
        "create_power_switch sw -domain PD -input_supply vdd "
        "-output_supply vdd_sw -control_port en "
        "-on_state {on vdd {en}} -off_state {off {!en}}\n")
    assert model.switches["sw"].domain == "PD"
    assert option_status("create_power_switch", "-domain") == MODELED


# ── add_pst_state ──────────────────────────────────────────────────────────

def test_add_pst_state_flags_are_modeled():
    model = _model(
        "create_pst pst -supplies {vdd vss}\n"
        "add_pst_state ON -pst pst -state {vdd ON vss ON} "
        "-is_directed -complete\n")
    row = model.psts["pst"].states[0]
    assert row.is_directed is True
    assert row.is_complete is True
    assert row.to_dict()["is_complete"] is True
    assert option_status("add_pst_state", "-is_directed") == MODELED
    assert option_status("add_pst_state", "-complete") == MODELED


# ── set_isolation / set_isolation_control ──────────────────────────────────

def test_set_isolation_modifiers_are_modeled():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation ISO -domain PD -isolation_supply_set SS "
        "-isolation_ground_net VSS -no_isolation -source -sink "
        "-diff_supply_only -force_isolation -use_equivalence -name iso_inst\n")
    iso = model.isolation[0]
    assert iso.isolation_supply_set == "SS"
    assert iso.isolation_ground_net == "VSS"
    assert iso.no_isolation is True
    assert iso.source is True
    assert iso.sink is True
    assert iso.diff_supply_only is True
    assert iso.force_isolation is True
    assert iso.use_equivalence is True
    assert iso.name == "iso_inst"


def test_set_isolation_control_supplies_and_location_are_modeled():
    model = _model(
        "create_power_domain PD\n"
        "set_isolation ISO -domain PD -isolation_supply VDD\n"
        "set_isolation_control -domain PD -isolation_signal iso_en "
        "-isolation_power_net VDD_ISO -isolation_ground_net VSS_ISO "
        "-location parent\n")
    iso = model.isolation[0]
    assert iso.control_power_net == "VDD_ISO"
    assert iso.control_ground_net == "VSS_ISO"
    assert iso.control_location == "parent"
    ctl = model.isolation_controls["PD"]
    assert ctl["power_net"] == "VDD_ISO"
    assert ctl["ground_net"] == "VSS_ISO"
    assert ctl["location"] == "parent"


# ── set_level_shifter_control / set_repeater_control ───────────────────────

def test_level_shifter_control_location_is_modeled():
    model = _model(
        "create_power_domain PD\n"
        "set_level_shifter LS -domain PD\n"
        "set_level_shifter_control -domain PD "
        "-level_shifter_signal ls_en -location parent\n")
    ls = model.level_shifters[0]
    assert ls.control_signal == "ls_en"
    assert ls.control_location == "parent"


def test_control_before_strategy_is_bound_after_the_walk():
    """Controls may legally precede the strategy they control."""
    model = _model(
        "set_level_shifter_control -domain PD "
        "-level_shifter_signal ls_en -location parent\n"
        "create_power_domain PD\n"
        "set_level_shifter LS -domain PD\n")
    ls = model.level_shifters[0]
    assert ls.control_signal == "ls_en"
    assert ls.control_location == "parent"


def test_repeater_control_location_is_modeled():
    model = _model(
        "create_power_domain PD\n"
        "set_repeater REP -domain PD\n"
        "set_repeater_control -domain PD "
        "-repeater_signal rep_en -location fanout\n")
    rep = model.repeaters[0]
    assert rep.control_signal == "rep_en"
    assert rep.control_location == "fanout"


# ── set_retention ──────────────────────────────────────────────────────────

def test_set_retention_ground_net_is_modeled():
    model = _model(
        "create_power_domain PD\n"
        "set_retention RET -domain PD -retention_power_net VDD "
        "-retention_ground_net VSS\n")
    ret = model.retentions[0]
    assert ret.retention_supply == "VDD"
    assert ret.retention_ground_net == "VSS"


# ── map_*_cell ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "map_isolation_cell", "map_level_shifter_cell",
    "map_retention_cell", "map_power_switch",
])
def test_map_cell_commands_populate_library_mappings(cmd):
    model = _model(
        f"{cmd} MAP -domain PD -lib_cells {{LIB_A LIB_B}} "
        "-elements {u1 u2}\n")
    assert model.library_mappings == [{
        "cmd": cmd,
        "domain": "PD",
        "lib_cells": ["LIB_A", "LIB_B"],
        "elements": ["u1", "u2"],
        "scope": ".",
        "line": 1,
        "file": "t.upf",
    }]


# ── update_supply_net ──────────────────────────────────────────────────────

def test_update_supply_net_resolve_updates_the_existing_net():
    model = _model(
        "create_supply_net vdd -resolve port\n"
        "update_supply_net vdd -resolve net\n")
    assert model.supply_nets["vdd"].resolve == "net"
    assert len(model.supply_nets) == 1


# ── Unmodeled options reach the support boundary ────────────────────────────
#
# Every accepted option is modeled now (all -update pairs included), so the
# unmodeled path is exercised by a model carrying an unmodeled-option entry
# directly: the support boundary must keep reporting any future unmodeled
# pair honestly instead of silently counting it as validated.

def test_update_is_modeled_for_every_command_that_accepts_it():
    updates = {(cmd, opt) for cmd, opts in _LEGAL_OPTIONS.items()
               for opt in opts if opt == "-update"}
    assert len(updates) == 30
    assert all(option_status(cmd, opt) == MODELED for cmd, opt in updates)
    assert JUSTIFICATION == {}


def test_unmodeled_option_entry_is_reported_with_provenance():
    model = _model("upf_version 3.0\n")
    model.unmodeled_options.append(
        {"command": "future_command", "option": "-future",
         "line": 2, "file": "t.upf"})
    report = compute_support_boundary(model)
    assert report.statuses["UNSUPPORTED"] == 1
    assert "future_command -future" in " ".join(report.notes)


def test_unmodeled_option_counts_distinct_pairs_not_occurrences():
    model = _model("upf_version 3.0\n")
    for _ in range(3):
        model.unmodeled_options.append(
            {"command": "future_command", "option": "-future",
             "line": 2, "file": "t.upf"})
    report = compute_support_boundary(model)
    assert report.statuses["UNSUPPORTED"] == 1


def test_modeled_options_do_not_produce_the_unmodeled_note():
    text = ("upf_version 3.0\n"
            "set_design_top top\n"
            "create_power_domain PD -include_scope -atomic -scope u1\n"
            "create_supply_port vdd -direction in\n"
            "create_supply_net vdd -resolve port -direction in -exclude\n"
            "connect_supply_net vdd -ports vdd -resolve net\n"
            "create_power_switch sw -domain PD -input_supply vdd "
            "-output_supply vdd_sw -control_port en "
            "-on_state {on vdd {en}} -off_state {off {!en}}\n"
            "create_pst pst -supplies {vdd}\n"
            "add_pst_state ON -pst pst -state {vdd ON} -is_directed -complete\n"
            "set_isolation iso -domain PD -isolation_ground_net vss "
            "-isolation_supply_set SS -no_isolation -source -sink "
            "-diff_supply_only -force_isolation -use_equivalence -name inst\n"
            "set_isolation_control -domain PD -isolation_power_net vdd "
            "-isolation_ground_net vss -location parent\n"
            "set_level_shifter ls -domain PD -threshold 0.8\n"
            "set_level_shifter_control -domain PD "
            "-level_shifter_signal en -location parent\n"
            "set_repeater rep -domain PD\n"
            "set_repeater_control -domain PD -repeater_signal ren "
            "-location parent\n"
            "set_retention ret -domain PD -retention_ground_net vss\n"
            "map_isolation_cell iso -domain PD -lib_cells {ISOL} "
            "-elements {u1}\n"
            "update_supply_net vdd -resolve net\n")
    result = _validate(text)
    assert result.check.model.unmodeled_options == []
    assert "accepted-but-unmodeled" not in " ".join(result.support.notes)


def test_update_options_are_never_recorded_as_unmodeled():
    model = _model("upf_version 3.0\ncreate_supply_net vdd -update\n")
    assert model.unmodeled_options == []


def test_unmodeled_options_do_not_double_count_unsupported_commands():
    model = _model("upf_version 3.0\nmake_banana foo\n")
    model.unmodeled_options.append(
        {"command": "future_command", "option": "-future",
         "line": 3, "file": "t.upf"})
    report = compute_support_boundary(model)
    assert report.statuses["UNSUPPORTED"] == 2  # 1 command + 1 option


def test_model_without_unmodeled_options_is_unchanged():
    model = _model("upf_version 3.0\ncreate_supply_port vdd -direction in\n")
    report = compute_support_boundary(model)
    assert report.statuses["UNSUPPORTED"] == 0
    assert not any("accepted-but-unmodeled" in n for n in report.notes)


# ── Grammar stays grammar: legal options are never UPF-002 errors ───────────

@pytest.mark.parametrize("text", [
    "create_supply_net vdd -direction in\n",
    "create_supply_net vdd -reuse -exclude\n",
    "create_power_domain PD -include_scope -atomic\n",
    "create_power_domain PD -scope u_core\n",
    "create_supply_port vdd -direction in -update\n",
    "connect_supply_net vdd -ports {p1} -resolve net\n",
    "set_isolation iso -domain PD -isolation_ground_net vss "
    "-diff_supply_only TRUE\n",
    "set_isolation iso -domain PD -isolation_supply_set SS "
    "-no_isolation -source -sink -force_isolation -use_equivalence "
    "-name inst\n",
    "set_isolation_control -domain PD -isolation_power_net VDD "
    "-isolation_ground_net VSS -location parent\n",
    "set_retention ret -domain PD -retention_ground_net VSS\n",
    "create_pst pst -supplies {vdd vss}\n"
    "add_pst_state s0 -pst pst -state {vdd ON} -is_directed -complete\n",
    "map_isolation_cell iso -domain PD -lib_cells {ISOL} -elements {u1}\n",
    "update_supply_net vdd -resolve net\n",
])
def test_legal_options_never_raise_upf002(text):
    assert "UPF-002" not in _codes("upf_version 3.0\nset_design_top top\n" + text)
