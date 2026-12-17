"""Regression tests for Tcl brace-group and variable normalization.

Two real-world normalization defects found on production AnyCore UPF:

* brace groups reaching a semantic rule unsplit (``{a {b c} d}`` was
  tokenized by ``strip("{}").split()``, which shredded nested and quoted
  elements into ``['a', '{b', 'c}', 'd']``);
* plain Tcl variable/loop constructs never being interpreted, so
  ``set_scope ${CURRENT_SCOPE}`` entered a scope literally named
  ``${CURRENT_SCOPE}`` and ``create_power_domain ${PD}`` invented a domain
  called ``${PD}`` whose cascaded UPF-020 was a hard error.

The fixes are bounded and deterministic: a Tcl list parser plus a tiny
expander (``set`` / ``unset`` / ``$name`` / ``foreach``) with hard caps.
Anything outside that subset must be marked, never guessed.
"""

from __future__ import annotations

from upf_insight.engine.engine import validate_records
from upf_insight.model.builder import (
    _pair_role,
    _pair_value,
    _split_opt,
    _split_pair,
    build_model,
)
from upf_insight.preprocess.upf_preprocess import (
    MAX_EXPANDED_RECORDS,
    MAX_EXPANSION_DEPTH,
    MAX_EXPR_LENGTH,
    MAX_EXPR_NODES,
    MAX_FOREACH_ITERATIONS,
    MAX_VARIABLE_LENGTH,
    preprocess,
    split_tcl_list,
    tcl_list_elements,
    tcl_raw_words,
    tcl_words,
)


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


def _result(text: str):
    return validate_records(preprocess(text, file="t.upf"))


# ---------------------------------------------------------------------------
# Tcl list parsing: brace groups, nested braces, quoted elements
# ---------------------------------------------------------------------------

def test_tcl_list_splits_a_flat_brace_group():
    # Braces preserve their content literally, spaces included (Tcl rule).
    assert split_tcl_list("{ a b c }") == [" a b c "]
    # A command reading that argument as a list then sees three elements.
    assert tcl_list_elements("{ a b c }") == ["a", "b", "c"]


def test_tcl_list_keeps_nested_braces_as_one_level():
    # Tcl strips one grouping level per list read; nested braces group again.
    assert split_tcl_list("{a {b c} d}") == ["a {b c} d"]
    assert tcl_list_elements("{a {b c} d}") == ["a", "b c", "d"]


def test_tcl_list_handles_quoted_elements():
    assert tcl_list_elements('{a "b c" d}') == ["a", "b c", "d"]
    assert tcl_list_elements('"one two" three') == ["one two", "three"]


def test_tcl_list_never_loses_or_invents_members():
    for value in ("{}", "  ", "{ }", "{a}", "{a b}", "a b"):
        parsed = tcl_list_elements(value)
        assert all(isinstance(p, str) for p in parsed)
        # No element may carry a half-open brace from a shredded group.
        assert not any(p.startswith("{") != p.endswith("}") for p in parsed)


def test_script_words_keep_groups_together():
    text = "connect_supply_net VDD -ports {a b} [foo bar]"
    assert tcl_words(text) == [
        "connect_supply_net", "VDD", "-ports", "a b", "[foo bar]"]
    # The raw spelling is what provenance-bearing consumers keep.
    assert tcl_raw_words(text)[3] == "{a b}"


def test_multiline_brace_group_with_continuation_is_one_list():
    text = (
        "upf_version 2.1\n"
        "create_supply_net VSS\n"
        "connect_supply_net VSS -ports {VSS  \\\n"
        "                              dom0/VSS  \\\n"
        "                              dom1/VSS }\n"
    )
    model = _model(text)
    assert sorted(model.supply_nets["VSS"].connected_to) == [
        "VSS", "dom0/VSS", "dom1/VSS"]


def test_brace_group_resolves_each_element_individually():
    """Every member of ``-ports {p1 p2 p3}`` is its own target."""
    text = (
        "upf_version 2.1\n"
        "create_supply_port p1\n"
        "create_supply_port p2\n"
        "create_supply_port p3\n"
        "create_supply_net VDD\n"
        "connect_supply_net VDD -ports {p1 p2 p3}\n"
    )
    result = _result(text)
    model = result.check.model
    assert model.supply_nets["VDD"].connected_to == ["p1", "p2", "p3"]
    assert not [f for f in result.check.findings if f.rule == "UPF-024"]


def test_nested_and_quoted_elements_are_not_shredded():
    text = (
        "upf_version 2.1\n"
        "create_supply_net VDD\n"
        'connect_supply_net VDD -ports {plain "quoted port" {pair inner}}\n'
    )
    targets = _model(text).supply_nets["VDD"].connected_to
    assert "plain" in targets
    assert "quoted port" in targets
    # A nested group is still one element - never the fragments '{pair'
    # and 'inner}'.
    assert not any(t.startswith("{") != t.endswith("}") for t in targets)


def test_scoped_target_resolves_to_the_declared_object():
    """``sub/VDD`` naming a declared port is not an unknown target.

    UPF-024 compares connect targets against bare port names while the model
    keys ports by scope; an exact scoped match must resolve instead of being
    reported as undeclared.
    """
    text = (
        "upf_version 2.1\n"
        "set_scope sub\n"
        "create_supply_port VDD\n"
        "set_scope ..\n"
        "create_supply_net top_vdd\n"
        "connect_supply_net top_vdd -ports {sub/VDD}\n"
    )
    result = _result(text)
    assert not [f for f in result.check.findings if f.rule == "UPF-024"]
    assert result.check.model.supply_nets["top_vdd"].connected_to == ["VDD"]


def test_unresolved_scoped_target_is_still_reported():
    """Negative control: a path that resolves to nothing keeps UPF-024."""
    text = (
        "upf_version 2.1\n"
        "create_supply_net VDD\n"
        "connect_supply_net VDD -ports {ghost_scope/VDD}\n"
    )
    codes = {f.rule for f in _result(text).check.findings}
    assert "UPF-024" in codes


def test_pair_helpers_use_tcl_list_semantics():
    # Tcl braces are grouping: the nested element's value is "net vdd_ret".
    assert _split_pair("{power {net vdd_ret}}") == ["power", "net vdd_ret"]
    assert _pair_value("{ctrl en0}") == "en0"
    assert _pair_role("{ctrl en0}") == "ctrl"
    assert _pair_value("en0") == "en0"
    assert _pair_role("en0") is None
    assert _split_opt(["-elements", "{u1 {u2 u3}}"], "-elements") == [
        "u1", "u2 u3"]


# ---------------------------------------------------------------------------
# Bounded Tcl subset: set / $var / ${var} / foreach
# ---------------------------------------------------------------------------

def test_set_and_dollar_substitution():
    model = _model(
        "upf_version 2.1\n"
        "set S btb\n"
        "set_scope $S\n"
        "create_supply_net VDD\n"
    )
    assert model.current_scope == "btb"
    assert "btb/VDD" in model.supply_nets


def test_braced_variable_form():
    model = _model(
        "upf_version 2.1\n"
        "set NAME core_a\n"
        "create_supply_net ${NAME}_vdd\n"
    )
    assert "core_a_vdd" in model.supply_nets


def test_nested_variables_resolve_at_assignment_time():
    model = _model(
        "upf_version 2.1\n"
        "set A foo\n"
        "set B ${A}_bar\n"
        "create_supply_net $B\n"
    )
    assert "foo_bar" in model.supply_nets


def test_set_with_a_literal_list_then_used_as_a_list():
    model = _model(
        "upf_version 2.1\n"
        "set L {a b}\n"
        "connect_supply_net VDD -ports $L\n"
    )
    assert model.supply_nets["VDD"].connected_to == ["a", "b"]


def test_foreach_expands_the_body_per_element():
    model = _model(
        "upf_version 2.1\n"
        "foreach x {a b} { create_power_domain PD_$x }\n"
    )
    assert sorted(model.domains) == ["PD_a", "PD_b"]


def test_foreach_multiple_variables():
    model = _model(
        "upf_version 2.1\n"
        "foreach {x y} {a 1 b 2} { create_power_domain PD_$x$y }\n"
    )
    assert sorted(model.domains) == ["PD_a1", "PD_b2"]


def test_foreach_braced_list_is_literal():
    """Braces suppress substitution inside a foreach list too."""
    model = _model(
        "upf_version 2.1\n"
        "set X b\n"
        "foreach x {a $X} { create_power_domain PD_$x }\n"
    )
    assert "PD_a" in model.domains
    assert "PD_$X" in model.domains


def test_foreach_iteration_cap_is_enforced():
    names = " ".join(f"e{i}" for i in range(100))
    model = _model(
        "upf_version 2.1\n"
        f"foreach x {{{names}}} {{ create_power_domain PD_$x }}\n"
    )
    assert len(model.domains) == MAX_FOREACH_ITERATIONS
    assert "PD_e0" in model.domains
    assert f"PD_e{MAX_FOREACH_ITERATIONS - 1}" in model.domains
    assert f"PD_e{MAX_FOREACH_ITERATIONS}" not in model.domains


def test_foreach_cap_is_reported_not_silent():
    names = " ".join(f"e{i}" for i in range(MAX_FOREACH_ITERATIONS + 1))
    records = preprocess(
        f"foreach x {{{names}}} {{ create_power_domain PD_$x }}\n", "t.upf")
    markers = [m for r in records for m in r.unresolved]
    assert any(m.startswith("foreach-iteration-cap") for m in markers)


def test_variable_growth_is_capped():
    """``set x $x$x`` must not double without bound."""
    lines = ["upf_version 2.1", "set X a"] + ["set X $X$X"] * 40
    records = preprocess("\n".join(lines), "t.upf")
    assert any(m == "variable-value-cap" for r in records for m in r.unresolved)


def test_total_expansion_budget_is_enforced():
    names = " ".join(str(i) for i in range(MAX_FOREACH_ITERATIONS))
    text = (f"foreach a {{{names}}} "
            f"{{ foreach b {{{names}}} {{ create_power_domain PD }} }}")
    records = preprocess(text, "t.upf")
    assert len(records) <= MAX_EXPANDED_RECORDS + 10
    assert any(m.startswith("expansion-budget-exhausted")
               for r in records for m in r.unresolved)


def test_braces_suppress_substitution():
    """Tcl does not substitute inside braces - the element stays literal."""
    model = _model(
        "upf_version 2.1\n"
        "set X btb\n"
        "create_power_domain PD -elements {$X}\n"
    )
    assert model.domains["PD"].elements == ["$X"]


def test_set_scope_command_substitution_is_modelled():
    """``[set_scope X]`` enters X and yields the previous scope.

    It is the one UPF command the bounded expander models (real UPF composes
    hierarchy with the save/restore idiom); no other UPF command is executed.
    """
    text = (
        "upf_version 2.1\n"
        "set CURRENT_SCOPE [set_scope btb]\n"
        "set_scope ${CURRENT_SCOPE}\n"
        "create_power_domain PD\n"
    )
    model = _model(text)
    assert model.current_scope == "."
    assert [change["scope"] for change in model.scope_changes] == ["btb", "."]
    assert "PD" in model.domains


def test_unresolved_variable_does_not_cascade_into_hard_errors():
    text = (
        "upf_version 2.1\n"
        "create_power_domain ${UNDEFINED_PD}\n"
        "create_supply_net VDD -domain ${UNDEFINED_PD}\n"
    )
    result = _result(text)
    codes = {f.rule for f in result.check.findings}
    assert "UPF-020" not in codes   # no phantom domain to judge
    assert "UPF-010" not in codes
    assert result.support.statuses["TCL_EXECUTION_REQUIRED"] >= 1
    # The resolvable part of the second command is still modelled.
    assert any(n.name == "VDD" for n in result.check.model.supply_nets.values())


def test_unresolved_switch_domain_does_not_cascade_into_upf_073():
    """A switch owned by an unexecuted Tcl domain must not be judged.

    Modelling it with a literal ``$PD`` domain would either invent an
    undefined-domain error or orphan its output supply and fire UPF-073 -
    both hard errors derived from a script that was never run.
    """
    text = (
        "upf_version 2.1\n"
        "set PD ${EXTERNAL_PD}\n"
        "create_power_domain $PD\n"
        "create_supply_net VDD\n"
        "create_supply_net VDD_SW\n"
        "create_power_switch SW -domain $PD -output_supply VDD_SW "
        "-input_supply VDD -control_port en "
        "-on_state {on VDD {en}} -off_state {off {!en}}\n"
    )
    result = _result(text)
    codes = {f.rule for f in result.check.findings}
    for cascade in ("UPF-073", "UPF-011", "UPF-020", "UPF-010"):
        assert cascade not in codes, (cascade, [f.message for f in result.check.findings])
    assert result.support.statuses["TCL_EXECUTION_REQUIRED"] >= 1


def test_unresolved_scope_is_not_entered():
    model = _model(
        "upf_version 2.1\n"
        "set_scope ${CURRENT_SCOPE}\n"
        "create_supply_net VDD\n"
    )
    assert model.current_scope == "."
    assert "VDD" in model.supply_nets


def test_if_true_branch_is_expanded():
    model = _model(
        "upf_version 2.1\n"
        "if {1} { create_power_domain PD_IF }\n"
    )
    assert "PD_IF" in model.domains


def test_if_condition_unresolved_is_marked_and_body_not_executed():
    text = (
        "upf_version 2.1\n"
        "if {$UNDEFINED} { create_power_domain PD_IF }\n"
    )
    records = preprocess(text, "t.upf")
    markers = [m for r in records for m in r.unresolved]
    assert any(m.startswith("expr-undefined-variable:") for m in markers)
    assert not _model(text).domains


def test_if_false_condition_skips_the_body():
    model = _model(
        "upf_version 2.1\n"
        "if {0} { create_power_domain PD_IF }\n"
    )
    assert not model.domains


def test_if_elseif_else_selects_exactly_one_branch():
    model = _model(
        "upf_version 2.1\n"
        "if {0} { create_power_domain A } "
        "elseif {1} { create_power_domain B } "
        "else { create_power_domain C }\n"
    )
    assert sorted(model.domains) == ["B"]


def test_if_else_branch_is_expanded_when_condition_is_false():
    model = _model(
        "upf_version 2.1\n"
        "if {0} { create_power_domain A } else { create_power_domain C }\n"
    )
    assert sorted(model.domains) == ["C"]


def test_if_body_must_be_literal():
    text = (
        "set BODY { create_power_domain PD }\n"
        "if {1} $BODY\n"
    )
    records = preprocess(text, "t.upf")
    assert any(m == "if-body-not-literal"
               for r in records for m in r.unresolved)
    assert "PD" not in _model(text).domains


def test_if_condition_error_is_reported_on_the_record():
    records = preprocess("if {1/0} { create_power_domain PD }\n", "t.upf")
    assert any(m == "expr-division-by-zero"
               for r in records for m in r.unresolved)


def test_if_condition_may_use_command_substitution():
    model = _model(
        "upf_version 2.1\n"
        "set L {a b c}\n"
        "if {[llength $L] > 2} { create_power_domain PD_MANY }\n"
        "if {[llength $L] < 2} { create_power_domain PD_FEW }\n"
    )
    assert sorted(model.domains) == ["PD_MANY"]


def test_if_depth_cap_is_enforced():
    depth = MAX_EXPANSION_DEPTH + 2
    text = "if {1} { " * depth + "create_power_domain PD" + " }" * depth
    records = preprocess(text + "\n", "t.upf")
    assert any(m == "if-depth-cap" for r in records for m in r.unresolved)


# ---------------------------------------------------------------------------
# Bounded command substitution and integer expressions
# ---------------------------------------------------------------------------

def test_command_substitution_reads_a_variable():
    model = _model(
        "upf_version 2.1\n"
        "set X btb\n"
        "create_power_domain [set X]\n"
    )
    assert "btb" in model.domains


def test_command_substitution_assigns_a_variable():
    model = _model(
        "upf_version 2.1\n"
        "set Y [set X 5]\n"
        "create_power_domain PD_$Y\n"
    )
    assert "PD_5" in model.domains


def test_command_substitution_lindex_llength_lrange():
    model = _model(
        "upf_version 2.1\n"
        "set L {a b c}\n"
        "create_supply_net [lindex $L 0]_vdd\n"
        "set N [llength $L]\n"
        "create_power_domain PD_$N\n"
        "set M [lrange $L 1 end]\n"
        "connect_supply_net VDD -ports $M\n"
    )
    assert "a_vdd" in model.supply_nets
    assert "PD_3" in model.domains
    assert model.supply_nets["VDD"].connected_to == ["b", "c"]


def test_command_substitution_list_helpers_round_trip():
    model = _model(
        "upf_version 2.1\n"
        "set J [join {a b c} ,]\n"
        "set S [split $J ,]\n"
        "set R [lreverse $S]\n"
        "set Q [lsort $R]\n"
        "connect_supply_net VDD -ports $Q\n"
    )
    assert model.supply_nets["VDD"].connected_to == ["a", "b", "c"]


def test_command_substitution_string_helpers():
    model = _model(
        "upf_version 2.1\n"
        "set X [string toupper abc]\n"
        "create_power_domain PD_$X\n"
    )
    assert "PD_ABC" in model.domains


def test_nested_command_substitution_resolves():
    model = _model(
        "upf_version 2.1\n"
        "set L {a b}\n"
        "set X [lindex [lreverse $L] 0]\n"
        "create_power_domain PD_$X\n"
    )
    assert "PD_b" in model.domains


def test_command_substitution_depth_cap_is_marked():
    expr = "{a}"
    for _ in range(MAX_EXPANSION_DEPTH + 2):
        expr = "[lindex " + expr + " 0]"
    records = preprocess(f"set X {expr}\n", "t.upf")
    assert any(m == "command-substitution-depth-cap"
               for r in records for m in r.unresolved)


def test_command_substitution_value_cap_is_marked():
    big = "x" * (MAX_VARIABLE_LENGTH - 10)
    text = (f"set A {{{big}}}\n"
            f"set B {{{big}}}\n"
            "set C [concat $A $B]\n")
    records = preprocess(text, "t.upf")
    assert any(m == "command-substitution-value-cap"
               for r in records for m in r.unresolved)


def test_non_scope_upf_command_substitution_keeps_a_precise_reason():
    """Only ``set_scope`` is modelled inside ``[...]``; other UPF commands are
    never run, because IEEE 1801 does not define their return value."""
    records = preprocess("set X [create_power_domain PD]\n", "t.upf")
    markers = [m for r in records for m in r.unresolved]
    assert "command-substitution-not-executed:create_power_domain" in markers


def test_undefined_external_variable_stays_marked():
    records = preprocess("set_scope ${CURRENT_SCOPE}\n", "t.upf")
    assert any(m == "undefined-variable:$CURRENT_SCOPE"
               for r in records for m in r.unresolved)


def test_bad_lindex_index_is_marked():
    records = preprocess("set X [lindex {a b} foo]\n", "t.upf")
    assert any(m == "lindex-index-not-integer:foo"
               for r in records for m in r.unresolved)


def test_expr_integer_arithmetic_and_precedence():
    model = _model(
        "upf_version 2.1\n"
        "set N [expr {2 + 3 * 4}]\n"
        "create_power_domain PD_$N\n"
    )
    assert "PD_14" in model.domains


def test_expr_comparison_and_boolean_short_circuit():
    model = _model(
        "upf_version 2.1\n"
        "set A [expr {3 > 2}]\n"
        "set B [expr {$A && 0}]\n"
        "set C [expr {0 && 1/0}]\n"
        "create_power_domain PD_$A$B$C\n"
    )
    assert "PD_100" in model.domains


def test_expr_variables_and_parentheses():
    model = _model(
        "upf_version 2.1\n"
        "set X 2\n"
        "set Y [expr {($X + 1) * 3}]\n"
        "create_power_domain PD_$Y\n"
    )
    assert "PD_9" in model.domains


def test_expr_division_by_zero_is_marked():
    records = preprocess("set X [expr {1 / 0}]\n", "t.upf")
    assert any(m == "expr-division-by-zero"
               for r in records for m in r.unresolved)
    model = _model(
        "upf_version 2.1\n"
        "set X [expr {1 / 0}]\n"
        "create_power_domain $X\n"
    )
    assert not model.domains


def test_expr_length_cap_is_marked():
    long_expr = " + ".join(["1"] * (MAX_EXPR_LENGTH // 4 + 1))
    records = preprocess(f"set X [expr {{{long_expr}}}]\n", "t.upf")
    assert any(m == "expr-length-cap"
               for r in records for m in r.unresolved)


def test_expr_node_cap_is_marked():
    half = MAX_EXPR_NODES // 2 + 1
    expr = "(" * half + "1" + ")" * half
    records = preprocess(f"set X [expr {{{expr}}}]\n", "t.upf")
    assert any(m == "expr-node-cap"
               for r in records for m in r.unresolved)


def test_expr_value_cap_is_marked():
    records = preprocess(
        "set X 999999999999999999999999999999999999999\n"
        "set Y [expr {$X * $X * $X * $X * $X}]\n", "t.upf")
    assert any(m == "expr-value-cap"
               for r in records for m in r.unresolved)


def test_incr_updates_the_variable():
    model = _model(
        "upf_version 2.1\n"
        "set X 1\n"
        "incr X 4\n"
        "create_power_domain PD_$X\n"
    )
    assert "PD_5" in model.domains


def test_incr_defaults_to_one_and_undefined_starts_at_zero():
    model = _model(
        "upf_version 2.1\n"
        "incr X\n"
        "create_power_domain PD_$X\n"
    )
    assert "PD_1" in model.domains


def test_incr_non_integer_is_marked():
    records = preprocess("set X abc\nincr X\n", "t.upf")
    assert any(m.startswith("incr-not-integer")
               for r in records for m in r.unresolved)


def test_unresolved_substitutions_do_not_cascade():
    text = (
        "upf_version 2.1\n"
        "set CURRENT_SCOPE [set_scope btb]\n"
        "set_scope ${CURRENT_SCOPE}\n"
        "create_power_domain PD\n"
        "create_supply_port VDD\n"
        "create_supply_port VSS\n"
        "create_supply_net VDD\n"
        "create_supply_net VSS\n"
        "set_domain_supply_net PD -primary_power_net VDD "
        "-primary_ground_net VSS\n"
    )
    result = _result(text)
    codes = {f.rule for f in result.check.findings}
    for cascade in ("UPF-010", "UPF-013", "UPF-015", "UPF-020", "UPF-073"):
        assert cascade not in codes, [f.message for f in result.check.findings]
    # The set_scope save/restore idiom is modelled (entered and restored), so
    # nothing here is left depending on unexecuted Tcl.
    assert result.support.statuses["TCL_EXECUTION_REQUIRED"] == 0


def test_anycore_external_variables_do_not_cascade():
    """The RamConfigurableAL pattern: variables defined by the flow driver."""
    text = (
        "upf_version 2.1\n"
        "create_power_domain ${PD_RAM_CONFIG}\n"
        "set PREVIOUS_SCOPE ${CURRENT_SCOPE}\n"
        "set CURRENT_SCOPE [set_scope PARTITIONED.ram_partitioned]\n"
        "create_supply_port VDD -domain ${PD_RAM_CONFIG}\n"
        "create_supply_net VDD -domain ${PD_RAM_CONFIG}\n"
        "set_domain_supply_net ${PD_RAM_CONFIG} -primary_power_net VDD "
        "-primary_ground_net VSS\n"
    )
    result = _result(text)
    codes = {f.rule for f in result.check.findings}
    for cascade in ("UPF-010", "UPF-013", "UPF-015", "UPF-020", "UPF-073"):
        assert cascade not in codes, [f.message for f in result.check.findings]
    markers = [m for r in preprocess(text, "t.upf") for m in r.unresolved]
    assert "undefined-variable:$PD_RAM_CONFIG" in markers
    assert "undefined-variable:$CURRENT_SCOPE" in markers


def test_source_is_recorded_as_tcl_execution_required():
    result = _result("upf_version 2.1\nsource ./common.upf\n")
    assert result.support.statuses["TCL_EXECUTION_REQUIRED"] >= 1


def test_list_serializer_round_trips():
    """``_tcl_list_string`` must be readable back by ``split_tcl_list``."""
    from upf_insight.preprocess.upf_preprocess import _tcl_list_string

    for elements in (["a", "b"], ["a b", "c"], ["", "x y"],
                     ['q"z', "$x", "[a]", "tab\there"]):
        assert split_tcl_list(_tcl_list_string(elements)) == elements


def test_malformed_tcl_never_crashes():
    for text in ("foreach x {a b\n", "set\n", "set x $\n", "foreach {a} {x\n",
                 "set x [unterminated\n"):
        records = preprocess(text, "t.upf")
        assert isinstance(records, list)


def test_expansion_is_deterministic():
    text = (
        "upf_version 2.1\n"
        "set L {a b}\n"
        "foreach x $L { create_power_domain PD_$x }\n"
    )
    first = preprocess(text, "t.upf")
    second = preprocess(text, "t.upf")
    assert first == second
