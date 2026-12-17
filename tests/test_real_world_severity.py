"""AnyCore-driven severity calibration regressions.

Each test here pins one adjudicated change from the real-world AnyCore
corpus (37 production files, docs/validation/REAL_WORLD_REPORT.md):

* UPF-030 unused declared state is a coverage gap -> warning, not error.
* UPF-041 reads the placement from set_isolation_control -location when the
  file gives one (AnyCore places every isolation cell in the parent) and only
  errors for a genuinely self-located strategy.
* UPF-010 does not call a power-switch supply port (``SW/vout``) undefined:
  create_power_switch defines it.
* UPF-073 credits a switch output that reaches a domain primary through
  connect_supply_net, while a switch output merely tied back to its own input
  is still an error.

Every positive case keeps the rule firing, so a calibration can never turn
into a silent deletion of the check.
"""

from __future__ import annotations

from upf_insight.engine.engine import validate_records
from upf_insight.engine.rules.rules_registry import get_rule
from upf_insight.preprocess.upf_preprocess import preprocess


def _findings(text: str):
    result = validate_records(preprocess(text, file="t.upf"))
    return result, result.check.findings


def _hits(findings, rule: str):
    return [f for f in findings if f.rule == rule]


# ---------------------------------------------------------------------------
# UPF-030 - declared state never used by the PST
# ---------------------------------------------------------------------------

_UNUSED_STATE = """
upf_version 3.0
set_design_top t
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
create_supply_net vss -resolve port
add_port_state vdd -state {ON 1.0} -state {OFF 0.0}
create_pst pst -supplies {vdd}
add_pst_state s_on -pst pst -state {vdd ON}
"""


def test_upf030_unused_state_is_warning_not_error():
    """A declared-but-unused state is a PST coverage gap, not a defect."""
    _, findings = _findings(_UNUSED_STATE)
    hits = _hits(findings, "UPF-030")
    assert hits, "UPF-030 must still fire on an unused declared state"
    assert {f.severity for f in hits} == {"warning"}
    # Severity calibration only: the fact is fully derivable from the UPF, so
    # the evidence boundary is unchanged (VALIDATED / UPF_ONLY), not PARTIAL.
    assert {f.support for f in hits} == {"VALIDATED"}
    assert get_rule("UPF-030").context == "UPF_ONLY"


# ---------------------------------------------------------------------------
# UPF-041 - isolation self-located in a switchable domain
# ---------------------------------------------------------------------------

_ISO_SWITCHABLE = """
upf_version 3.0
set_design_top t
create_power_domain d
create_supply_net vdd -domain d
create_supply_net vss -domain d
create_supply_net vdd_sw -domain d
set_domain_supply_net d -primary_power_net vdd_sw -primary_ground_net vss
create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw \\
    -control_port en
set_isolation iso -domain d -location self -isolation_supply vdd \\
    -clamp_value 0 -applies_to outputs
"""


def test_upf041_explicit_self_is_still_error():
    """-location self in a switchable domain stays a hard error."""
    _, findings = _findings(_ISO_SWITCHABLE)
    hits = _hits(findings, "UPF-041")
    assert hits, "UPF-041 must fire for an explicitly self-located strategy"
    assert {f.severity for f in hits} == {"error"}


def test_upf041_control_parent_supersedes_default_self():
    """set_isolation_control -location parent is the placement that governs.

    ActiveList.upf: set_isolation carries no -location (so the model default
    is 'self') while its control explicitly places the cells in the parent.
    Reading only the default invented 69 errors on AnyCore.
    """
    text = _ISO_SWITCHABLE + (
        "set_isolation_control iso -domain d -isolation_signal iso_en \\\n"
        "    -isolation_sense high -location parent\n")
    _, findings = _findings(text)
    assert not _hits(findings, "UPF-041")


# ---------------------------------------------------------------------------
# UPF-010 - undefined supply reference
# ---------------------------------------------------------------------------

_SWITCH_PORT_REF = """
upf_version 3.0
set_design_top t
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
create_supply_net vss -resolve port
create_supply_net vdd_sw
create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw \\
    -control_port en
add_port_state sw/vout -state {ON 1.0}
create_pst pst -supplies {sw/vout}
add_pst_state s_on -pst pst -state {sw/vout ON}
"""


def test_upf010_switch_supply_port_is_defined():
    """``SW/vout`` is defined by create_power_switch, not an unknown supply."""
    _, findings = _findings(_SWITCH_PORT_REF)
    assert not [f for f in _hits(findings, "UPF-010")
                if "sw/vout" in f.message]


def test_upf010_genuinely_undefined_supply_is_still_error():
    text = """
upf_version 3.0
set_design_top t
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
create_power_switch sw -input_supply_port vdd -output_supply_port ghost \\
    -control_port en
"""
    _, findings = _findings(text)
    hits = _hits(findings, "UPF-010")
    assert hits, "an undefined switch output must still be reported"
    assert {f.severity for f in hits} == {"error"}
    assert any("ghost" in f.message for f in hits)


# ---------------------------------------------------------------------------
# UPF-073 - switch output unused
# ---------------------------------------------------------------------------

_SWITCH_OUTPUT_WIRED = """
upf_version 3.0
set_design_top t
create_supply_port VDD -direction in
create_supply_net VDD -resolve port
create_supply_net VSS -resolve port
set_scope u_child
create_power_domain PD
create_supply_port VDD
create_supply_net VDD
create_supply_net VSS
set_domain_supply_net u_child/PD -primary_power_net u_child/VDD \\
    -primary_ground_net u_child/VSS
set_scope ..
create_supply_net SW_OUT
connect_supply_net SW_OUT -ports {u_child/VDD}
create_power_switch SW -input_supply_port VDD -output_supply_port SW_OUT \\
    -control_port EN
"""


def test_upf073_output_wired_to_domain_primary_is_not_an_error():
    """AnyCore wires PD_x/VDD from the switch output via connect_supply_net."""
    _, findings = _findings(_SWITCH_OUTPUT_WIRED)
    assert not _hits(findings, "UPF-073")


_ORPHAN_SWITCH = """
upf_version 3.0
set_design_top t
create_supply_port vdd -direction in
create_supply_net vdd -resolve port
create_supply_net vss -resolve port
create_supply_net sw_out
create_power_switch sw -input_supply_port vdd -output_supply_port sw_out \\
    -control_port en
create_power_domain d
set_domain_supply_net d -primary_power_net vdd -primary_ground_net vss
"""


def test_upf073_orphan_switch_output_is_still_error():
    _, findings = _findings(_ORPHAN_SWITCH)
    hits = _hits(findings, "UPF-073")
    assert hits, "an orphaned switch output must still be an error"
    assert {f.severity for f in hits} == {"error"}


def test_upf073_output_tied_to_own_input_is_still_error():
    """A switch output shorted to its input is not a load: the switch is bypassed."""
    text = _ORPHAN_SWITCH.replace(
        "create_supply_net sw_out\n",
        "create_supply_net sw_out\nconnect_supply_net sw_out -ports vdd\n")
    _, findings = _findings(text)
    assert _hits(findings, "UPF-073")


_AMBIGUOUS_SCOPE = """
upf_version 3.0
set_design_top t
create_supply_port VDD -direction in
create_supply_net VDD -resolve port
create_supply_net VSS -resolve port
set_scope u_child
create_power_domain PD
create_supply_port VDD
create_supply_net VDD
create_supply_net VSS
set_domain_supply_net u_child/PD -primary_power_net VDD \\
    -primary_ground_net VSS
set_scope ..
create_supply_net SW_OUT
connect_supply_net SW_OUT -ports {u_child/VDD}
create_power_switch SW -input_supply_port VDD -output_supply_port SW_OUT \\
    -control_port EN
"""


def test_upf073_scope_ambiguous_connection_is_warning():
    """Bare-name aliasing cannot decide whether the output is a load or a short.

    ``connect_supply_net SW_OUT -ports {u_child/VDD}`` is reduced to the bare
    ``VDD``, which is also the switch input, so the unused-output claim is not
    provable. It must be a PARTIAL advisory, never a hard error.
    """
    _, findings = _findings(_AMBIGUOUS_SCOPE)
    hits = _hits(findings, "UPF-073")
    assert hits, "UPF-073 must still surface the undecidable connection"
    assert {f.severity for f in hits} == {"warning"}
    assert {f.support for f in hits} == {"PARTIAL"}
