"""Hierarchical identity and design context - top-level composition tests.

Three defects measured on the real AnyCore hierarchy:

* **Scope spelling**: ``set_scope /a`` stores keys as ``/a/VDD`` while UPF
  references are commonly written ``a/VDD``. IEEE 1801 says both spellings
  name the same scope, so every lookup must try both instead of comparing raw
  strings.
* **Domain typing**: a domain whose primary power is wired to a switch output
  through ``connect_supply_net`` is SWITCHABLE even when the switch output is
  not literally the domain's power name; ALWAYS_ON comes only from explicit
  evidence (port attribute, or a parent/mapped supply that is always-on),
  never from a name.
* **UPF-016**: with a design context supplied, ``set_scope`` targets are
  verified against the hierarchy instead of being declared unverifiable.

Flat designs keep their historical output, and every derivation is
deterministic.
"""

from __future__ import annotations

import json

from upf_insight.engine.design.design_context import DesignContext
from upf_insight.engine.engine import validate, validate_records
from upf_insight.model.builder import build_model
from upf_insight.model.power_model import resolve_scoped_key
from upf_insight.preprocess.upf_preprocess import preprocess

EXAMPLES = "tests/examples"


def _validate(text: str, design: DesignContext | None = None):
    records = preprocess(text, file="t.upf")
    return validate_records(records, design=design) if design is not None \
        else validate_records(records)


def _codes(result) -> set:
    return {f.rule for f in result.check.findings}


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


# ---------------------------------------------------------------------------
# 1. Scope spelling: `/a/VDD` and `a/VDD` are the same object
# ---------------------------------------------------------------------------

_SPELLING_UPF = """
upf_version 3.0
set_design_top top
set_scope /a
create_supply_net VDD -resolve port
create_supply_port VDD -direction in
set_scope ..
create_supply_net top_vdd -resolve net
connect_supply_net top_vdd -ports {a/VDD}
"""


def test_supply_declared_in_absolute_scope_resolves_from_relative_reference():
    model = _model(_SPELLING_UPF)
    # The declaration keeps the spelling it was written with ...
    assert "/a/VDD" in model.supply_nets
    # ... and the resolver treats both spellings as the same scope.
    assert resolve_scoped_key(model.supply_nets, "a/VDD", ".") == "/a/VDD"
    assert resolve_scoped_key(model.supply_nets, "/a/VDD", ".") == "/a/VDD"


def test_scoped_connect_target_is_not_an_unknown_supply():
    # UPF-024 is the observable consequence: the target is declared, only the
    # leading slash differs, so it must not be reported.
    result = _validate(_SPELLING_UPF)
    assert "UPF-024" not in _codes(result)


# ---------------------------------------------------------------------------
# 2. Domain typing from supply connectivity
# ---------------------------------------------------------------------------

_CONNECTED_SWITCH_UPF = """
upf_version 3.0
set_design_top top
create_power_domain PD_A
create_supply_net vdd_in -resolve net
create_supply_net vdd_sw -resolve net
create_supply_net vdd_mid -resolve net
create_supply_net vdd_dom -resolve net
create_power_switch SW -input_supply_port vdd_in -output_supply_port vdd_sw \\
    -control_port en -on_state {on vdd_in {en}} -off_state {off vdd_in {!en}}
set_domain_supply_net PD_A -primary_power_net vdd_dom
connect_supply_net vdd_sw -ports {vdd_mid}
connect_supply_net vdd_mid -ports {vdd_dom}
"""


def test_domain_powered_through_supply_connectivity_is_switchable():
    result = _validate(_CONNECTED_SWITCH_UPF)
    info = {d.name: d for d in result.relations.domains}["PD_A"]
    # Two connect hops away from the switch output - still the same rail.
    assert info.type == "SWITCHABLE"
    assert info.switch == "SW"


def test_switch_input_domain_is_not_switchable():
    """The input side of a switch is upstream, never gated by it."""
    text = _CONNECTED_SWITCH_UPF.replace(
        "set_domain_supply_net PD_A -primary_power_net vdd_dom",
        "set_domain_supply_net PD_A -primary_power_net vdd_in")
    info = {d.name: d for d in _validate(text).relations.domains}["PD_A"]
    assert info.type == "UNKNOWN"


def test_always_on_input_does_not_make_the_switched_domain_always_on():
    """always-on evidence never crosses a switch: the output is gated."""
    text = _CONNECTED_SWITCH_UPF.replace(
        "create_supply_net vdd_dom -resolve net",
        "create_supply_net vdd_dom -resolve net\n"
        "set_port_attributes vdd_in -attribute {always_on true}")
    info = {d.name: d for d in _validate(text).relations.domains}["PD_A"]
    assert info.type == "SWITCHABLE"


_AON_ATTRIBUTE_UPF = """
upf_version 3.0
set_design_top top
create_power_domain PD_AON
set_port_attributes PD_AON -attribute {always_on true}
create_supply_net vdd -resolve net
set_domain_supply_net PD_AON -primary_power_net vdd
"""


def test_explicitly_always_on_domain_stays_always_on():
    info = {d.name: d for d in _validate(_AON_ATTRIBUTE_UPF).relations.domains}
    assert info["PD_AON"].type == "ALWAYS_ON"


def test_always_on_is_never_guessed_from_a_name():
    """A domain called ``always_on`` with an ``aon_vdd`` rail is still UNKNOWN."""
    text = """
upf_version 3.0
set_design_top top
create_power_domain always_on
create_supply_net aon_vdd -resolve net
set_domain_supply_net always_on -primary_power_net aon_vdd
"""
    info = {d.name: d for d in _validate(text).relations.domains}
    assert info["always_on"].type == "UNKNOWN"


def test_always_on_propagates_from_a_mapped_parent_supply():
    """load_upf -supply {local parent}: an always-on parent proves the local."""
    parent = """
upf_version 3.0
set_design_top top
create_supply_net parent_vdd -resolve net
set_port_attributes parent_vdd -attribute {always_on true}
load_upf child.upf -scope child -supply {local_vdd parent_vdd}
"""
    child = """
create_supply_net local_vdd -resolve net
create_power_domain PD_CHILD
set_domain_supply_net PD_CHILD -primary_power_net local_vdd
"""
    records = preprocess(parent, file="parent.upf")
    # The child file starts in the scope load_upf put it in.
    records += preprocess(child, file="child.upf", initial_scope="child")
    info = {d.name: d for d in validate_records(records).relations.domains}
    assert "child/PD_CHILD" in info
    assert info["child/PD_CHILD"].type == "ALWAYS_ON"


# ---------------------------------------------------------------------------
# 3. UPF-016 with a design context
# ---------------------------------------------------------------------------

_SCOPE_UPF = """
upf_version 3.0
set_design_top soc_top
set_scope /u_a
set_scope u_leaf
set_scope /ghost_block
set_scope .
"""

_SCOPE_DESIGN = DesignContext.from_dict({
    "instances": {},
    "scoped_instances": {
        "soc_top": {"module": "soc_top", "sequential": False},
        "soc_top/u_a": {"module": "block_a", "sequential": False},
        "soc_top/u_a/u_leaf": {"module": "leaf", "sequential": True},
    },
    "children": {
        "soc_top": ["u_a"],
        "soc_top/u_a": ["u_leaf"],
    },
    "ports": [],
    "signals": {},
    "pg_pins": {},
})


def test_upf016_with_netlist_resolves_existing_targets_and_warns_for_absent():
    result = _validate(_SCOPE_UPF, design=_SCOPE_DESIGN)
    hits = [f for f in result.check.findings if f.rule == "UPF-016"]
    # One aggregated advisory for the genuinely absent scope only.
    assert len(hits) == 1
    assert "ghost_block" in hits[0].message
    assert "u_a" not in hits[0].message
    assert hits[0].support == "NETLIST_REQUIRED"


def test_upf016_without_netlist_stays_advisory():
    result = _validate(_SCOPE_UPF)
    hits = [f for f in result.check.findings if f.rule == "UPF-016"]
    # Unchanged historical behavior: one advisory per unique target.
    assert len(hits) == 3
    assert {f.support for f in hits} == {"NETLIST_REQUIRED"}
    assert all("cannot be verified without a netlist" in f.message
               for f in hits)


def test_upf016_aggregates_unresolved_targets_per_file():
    design = DesignContext.from_dict({
        "instances": {},
        "scoped_instances": {"soc_top": {"module": "soc_top",
                                         "sequential": False}},
        "children": {"soc_top": ["u_real"]},
        "ports": [], "signals": {}, "pg_pins": {},
    })
    text = """
upf_version 3.0
set_design_top soc_top
set_scope /missing_one
set_scope /missing_two
"""
    result = _validate(text, design=design)
    hits = [f for f in result.check.findings if f.rule == "UPF-016"]
    assert len(hits) == 1
    assert "missing_one" in hits[0].message and "missing_two" in hits[0].message


# ---------------------------------------------------------------------------
# 4. Flat regression + determinism
# ---------------------------------------------------------------------------

def test_flat_fixture_output_is_unchanged():
    result = validate([f"{EXAMPLES}/flat_multidomain/flat_multidomain.upf"])
    types = {d.name: d.type for d in result.relations.domains}
    assert types == {"PD_AON": "ALWAYS_ON", "PD_A": "SWITCHABLE",
                     "PD_B": "SWITCHABLE", "PD_C": "SWITCHABLE",
                     "PD_SRAM": "ALWAYS_ON"}


def test_two_runs_are_deterministic():
    def run():
        return validate([f"{EXAMPLES}/flat_multidomain/flat_multidomain.upf"])

    first, second = run(), run()
    assert json.dumps(first.to_dict(), sort_keys=True, default=str) == \
        json.dumps(second.to_dict(), sort_keys=True, default=str)
    a = _validate(_CONNECTED_SWITCH_UPF)
    b = _validate(_CONNECTED_SWITCH_UPF)
    assert json.dumps(a.relations.to_dict(), sort_keys=True) == \
        json.dumps(b.relations.to_dict(), sort_keys=True)
