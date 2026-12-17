"""Domain-scoped supply declarations and scoped supply references.

AnyCore's RamPartitionedAL.upf declares supplies at top scope while giving
each one an owning power domain (``create_supply_net VDD -domain
INST_LOOP[0].ram_instance/PD_PART0``) and then references them by that
instance-qualified path (``INST_LOOP[0].ram_instance/VDD``). Before this
regression set, the declaration was keyed at the cursor scope (so eight
domains all redefined ``VDD``) and the reference never matched, cascading into
UPF-013 duplicates, UPF-010 undefined supplies and UPF-015 self-cycles.

Resolution contract under test:

* a supply created with ``-domain D`` is keyed in D's effective scope;
* a scoped reference resolves exact key first, then by UPF scope walking;
* ambiguity or an unknown domain never invents a scope - it falls back to the
  old behavior and is recorded;
* supplies without ``-domain`` keep their historical keys.
"""

from __future__ import annotations

import json

from upf_insight.engine.engine import validate_records
from upf_insight.model.builder import _resolve_scoped_key, build_model
from upf_insight.preprocess.upf_preprocess import preprocess


def _model(text: str):
    return build_model(preprocess(text, file="t.upf"))


def _result(text: str):
    return validate_records(preprocess(text, file="t.upf"))


def _codes(text: str) -> set:
    return {f.rule for f in _result(text).check.findings}


# ---------------------------------------------------------------------------
# -domain keys the supply in the domain's scope
# ---------------------------------------------------------------------------

def test_domain_scoped_supply_resolves_from_its_scoped_reference():
    """``VDD -domain PD_A`` is the object ``a/VDD`` refers to.

    The supply is created at top scope but owned by a domain living in
    ``a``; the scoped reference must reach that same declaration - neither a
    phantom top-level net (UPF-010/013) nor a self-connection (UPF-015).
    """
    text = (
        "upf_version 2.1\n"
        "set_scope a\n"
        "create_power_domain PD_A\n"
        "create_supply_port VDD\n"
        "set_scope ..\n"
        "create_supply_net VDD -domain PD_A\n"
        "connect_supply_net a/VDD -ports {a/VDD}\n"
        "set_domain_supply_net a/PD_A -primary_power_net a/VDD\n"
    )
    result = _result(text)
    model = result.check.model
    assert "a/VDD" in model.supply_nets
    # The scoped reference did not manufacture a second, top-level net.
    assert set(model.supply_nets) == {"a/VDD"}
    assert set(model.supply_ports) == {"a/VDD"}
    # The reference and the declaration are the same object.
    assert model.supply_nets["a/VDD"].connected_to == ["VDD"]
    assert not _codes(text) & {"UPF-010", "UPF-013", "UPF-015"}


def test_same_supply_name_in_two_domains_stays_two_objects():
    """VDD owned by PD_A and by PD_B are distinct supplies, not duplicates."""
    text = (
        "upf_version 2.1\n"
        "create_power_domain PD_A -scope a\n"
        "create_power_domain PD_B -scope b\n"
        "create_supply_net VDD -domain PD_A\n"
        "create_supply_net VDD -domain PD_B\n"
        "create_supply_port VDD -domain PD_A\n"
        "create_supply_port VDD -domain PD_B\n"
        "set_domain_supply_net a/PD_A -primary_power_net a/VDD\n"
        "set_domain_supply_net b/PD_B -primary_power_net b/VDD\n"
    )
    model = _model(text)
    assert "a/VDD" in model.supply_nets and "b/VDD" in model.supply_nets
    assert model.supply_nets["a/VDD"] is not model.supply_nets["b/VDD"]
    assert model.supply_nets["a/VDD"].scope == "a"
    assert model.supply_nets["b/VDD"].scope == "b"
    assert model.duplicate_definitions == []
    assert "UPF-013" not in _codes(text)
    assert "UPF-020" not in _codes(text)


def test_top_level_supply_without_domain_keeps_its_old_key():
    """A supply with no -domain is global and resolves from nested scopes."""
    text = (
        "upf_version 2.1\n"
        "create_supply_net VDD\n"
        "create_supply_port VDD\n"
        "set_scope a\n"
        "create_supply_net LOCAL\n"
        "connect_supply_net VDD -ports {VDD}\n"
        "set_scope ..\n"
    )
    model = _model(text)
    # Historical spelling: the global supply is the bare key, never a/VDD.
    assert "VDD" in model.supply_nets
    assert "a/VDD" not in model.supply_nets
    assert "a/LOCAL" in model.supply_nets
    # The reference inside scope a resolved up to the global declaration.
    assert model.supply_nets["VDD"].connected_to == ["VDD"]
    assert "UPF-010" not in _codes(text)


# ---------------------------------------------------------------------------
# set_domain_supply_net resolves both the domain and its nets
# ---------------------------------------------------------------------------

def test_set_domain_supply_net_on_scoped_domain_clears_upf_020():
    """A scoped domain path names the declared domain, not a new one."""
    text = (
        "upf_version 2.1\n"
        "create_power_domain PD_PART0 -scope INST_LOOP[0].ram_instance\n"
        "create_supply_net VDD -domain INST_LOOP[0].ram_instance/PD_PART0\n"
        "create_supply_net VSS -domain INST_LOOP[0].ram_instance/PD_PART0\n"
        "set_domain_supply_net INST_LOOP[0].ram_instance/PD_PART0 "
        "-primary_power_net INST_LOOP[0].ram_instance/VDD "
        "-primary_ground_net INST_LOOP[0].ram_instance/VSS\n"
    )
    result = _result(text)
    model = result.check.model
    # Exactly the declared domain - no phantom 'INST_LOOP[0].../PD_PART0'.
    assert list(model.domains) == ["PD_PART0"]
    dom = model.domains["PD_PART0"]
    assert dom.primary_supply_sets["primary_power_net"] == \
        "INST_LOOP[0].ram_instance/VDD"
    assert "UPF-020" not in {f.rule for f in result.check.findings}
    assert "UPF-010" not in {f.rule for f in result.check.findings}


# ---------------------------------------------------------------------------
# Unresolvable -domain: keep old behavior, record, never guess
# ---------------------------------------------------------------------------

def test_unresolvable_domain_does_not_crash_or_invent_a_scope():
    text = (
        "upf_version 2.1\n"
        "create_supply_net VDD -domain GHOST\n"
        "set_scope a\n"
        "create_supply_net VSS -domain GHOST\n"
    )
    result = _result(text)
    model = result.check.model
    # Old behavior: the supply stays in the current cursor scope.
    assert "VDD" in model.supply_nets
    assert "a/VSS" in model.supply_nets
    assert not any("GHOST" in key for key in model.supply_nets)
    # The miss is recorded on the syntax ledger instead of being guessed.
    markers = [s for s in model.syntax_issues if s.get("rule") == "SCOPE"]
    assert len(markers) == 2
    assert all("GHOST" in s["message"] for s in markers)
    assert all(s["support"] == "PARTIAL" for s in markers)


def test_set_domain_supply_net_with_unknown_domain_keeps_old_behavior():
    """An unresolvable domain name is still created, exactly as before."""
    text = (
        "upf_version 2.1\n"
        "set_domain_supply_net GHOST -primary_power_net VDD\n"
    )
    model = _model(text)
    assert "GHOST" in model.domains
    assert model.domains["GHOST"].primary_supply_sets["primary_power_net"] == "VDD"


# ---------------------------------------------------------------------------
# Resolution helper contract
# ---------------------------------------------------------------------------

def test_resolver_prefers_exact_then_walks_up_and_never_guesses():
    table = {"top/vdd": {}, "top/sub/vdd": {}, "other/aux": {}}
    # Exact key wins even when a shorter spelling also exists.
    assert _resolve_scoped_key(table, "top/sub/vdd", ".") == "top/sub/vdd"
    # Absolute and relative spellings are the same scope.
    assert _resolve_scoped_key(table, "vdd", "/top/sub") == "top/sub/vdd"
    # Walking up reaches the parent declaration.
    assert _resolve_scoped_key(table, "vdd", "top/sub/deep") == "top/sub/vdd"
    # An ambiguous bare name is never resolved by stripping the path.
    assert _resolve_scoped_key(table, "ghost/vdd", ".") is None
    two = {"a/vdd": {}, "b/vdd": {}}
    assert _resolve_scoped_key(two, "vdd", ".", bare_fallback=True) is None
    assert _resolve_scoped_key(two, "x/vdd", ".", bare_fallback=True) is None


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

def test_two_builds_are_equal():
    text = (
        "upf_version 2.1\n"
        "create_power_domain PD_A -scope a\n"
        "create_power_domain PD_B -scope b\n"
        "create_supply_net VDD -domain PD_A\n"
        "create_supply_net VDD -domain PD_B\n"
        "create_supply_port VDD -domain PD_A\n"
        "connect_supply_net a/VDD -ports {a/VDD b/VDD}\n"
        "set_domain_supply_net a/PD_A -primary_power_net a/VDD\n"
        "set_domain_supply_net b/PD_B -primary_power_net b/VDD\n"
    )
    first = _model(text)
    second = _model(text)
    assert json.dumps(first.to_dict(), sort_keys=True) == \
        json.dumps(second.to_dict(), sort_keys=True)
