"""Option contract: what each grammar-legal UPF option actually buys.

``_LEGAL_OPTIONS`` in :mod:`upf_insight.model.builder` answers "may this
option appear?" (UPF-002). It does not answer "does the model carry it?".
Those are different questions: an option can be legal and still be accepted
and dropped, in which case the author's intent silently disappears while the
file keeps counting as VALIDATED.

This module answers the second question for every accepted pair:

* :data:`MODELED` - the builder reads the option and its value reaches the
  model (or a rule reasoning over the model).
* :data:`ACCEPTED_UNMODELED` - the option is accepted for grammar
  compatibility but never read; :data:`JUSTIFICATION` records why.

:func:`option_status` is deliberately conservative: an option with no entry
is ACCEPTED_UNMODELED, never MODELED. A newly accepted option therefore
surfaces as unsupported until someone models it or classifies it explicitly.
"""

from __future__ import annotations

from typing import Dict, Set, Tuple

MODELED = "MODELED"
ACCEPTED_UNMODELED = "ACCEPTED_UNMODELED"

#: Options the builder actually reads (via ``_get_opt`` / ``_split_opt`` /
#: ``_get_flag`` / ``_supply_value`` / direct argument access) and carries
#: into the model.
_MODELED_OPTIONS: Dict[str, Set[str]] = {
    "create_power_domain": {"-elements", "-primary_supply_set", "-supply",
                            "-exclude_elements", "-include_scope", "-scope",
                            "-atomic"},
    "load_upf": {"-scope", "-supply"},
    "create_supply_net": {"-resolve", "-domain", "-direction", "-reuse",
                          "-exclude"},
    "create_supply_port": {"-direction", "-domain"},
    "create_supply_set": {"-function", "-power", "-ground"},
    "connect_supply_net": {"-ports", "-nets", "-resolve"},
    "create_power_switch": {"-input_supply", "-output_supply",
                            "-input_supply_port", "-output_supply_port",
                            "-control_port", "-on_state", "-off_state",
                            "-domain"},
    "add_port_state": {"-state"},
    "add_supply_state": {"-state"},
    "add_power_state": {"-state"},
    "create_pst": {"-supplies"},
    "add_pst_state": {"-pst", "-state", "-is_directed", "-complete"},
    "add_state_transition": {"-state", "-next_state"},
    "set_isolation": {"-domain", "-elements", "-exclude_elements",
                      "-isolation_supply", "-isolation_power_net",
                      "-isolation_ground_net", "-isolation_supply_set",
                      "-clamp_value", "-location", "-applies_to",
                      "-isolation_signal", "-no_isolation", "-source",
                      "-sink", "-diff_supply_only", "-force_isolation",
                      "-name", "-use_equivalence"},
    "set_level_shifter": {"-domain", "-elements", "-exclude_elements",
                          "-location", "-threshold", "-rule", "-applies_to"},
    "set_retention": {"-domain", "-elements", "-exclude_elements",
                      "-retention_supply", "-retention_power_net",
                      "-retention_ground_net", "-save_signal",
                      "-restore_signal"},
    "set_repeater": {"-domain", "-elements", "-repeater_supply", "-location",
                     "-driver_type", "-sense", "-inverted", "-repeater_signal",
                     "-repeater_isolation_supply"},
    "set_isolation_control": {"-domain", "-isolation_signal",
                              "-isolation_sense", "-isolation_condition",
                              "-isolation_power_net", "-isolation_ground_net",
                              "-location"},
    "set_retention_control": {"-domain", "-retention_signal", "-save_signal",
                              "-restore_signal"},
    "set_level_shifter_control": {"-domain", "-level_shifter_signal",
                                  "-location"},
    "set_repeater_control": {"-domain", "-repeater_signal", "-location"},
    "set_domain_supply_net": {"-primary_power_net", "-primary_ground_net"},
    "set_port_attributes": {"-ports", "-elements", "-applies_to",
                            "-driver_supply", "-receiver_supply",
                            "-clamp_value", "-sink_off_clamp",
                            "-source_off_clamp", "-unconnected",
                            "-repeater_supply", "-attribute"},
    "set_equivalent": {"-nets", "-ports", "-sets"},
    "update_supply_net": {"-resolve"},
    "update_supply_set": {"-function", "-power", "-ground"},
    "map_isolation_cell": {"-domain", "-lib_cells", "-elements"},
    "map_level_shifter_cell": {"-domain", "-lib_cells", "-elements"},
    "map_retention_cell": {"-domain", "-lib_cells", "-elements"},
    "map_power_switch": {"-domain", "-lib_cells", "-elements"},
    "upf_promote": {"-net", "-port", "-set", "-domain"},
    "upf_demote": {"-net", "-port", "-set", "-domain"},
}

#: Options the grammar accepts but no dispatch branch reads. These are legal
#: UPF, so they must not become UPF-002 errors; they are recorded on the model
#: when used and reported as UNSUPPORTED by the support boundary. Every pair
#: here carries a reason in :data:`JUSTIFICATION`.
_ACCEPTED_UNMODELED_OPTIONS: Dict[str, Set[str]] = {
    "create_power_domain": {"-update"},
    "load_upf": {"-update"},
    "create_supply_net": {"-update"},
    "create_supply_port": {"-update"},
    "create_supply_set": {"-update"},
    "create_power_switch": {"-update"},
    "add_port_state": {"-update"},
    "add_supply_state": {"-update"},
    "add_power_state": {"-update"},
    "create_pst": {"-update"},
    "add_pst_state": {"-update"},
    "set_isolation": {"-update"},
    "set_level_shifter": {"-update"},
    "set_retention": {"-update"},
    "set_repeater": {"-update"},
    "set_isolation_control": {"-update"},
    "set_retention_control": {"-update"},
    "set_level_shifter_control": {"-update"},
    "set_repeater_control": {"-update"},
    "set_domain_supply_net": {"-update"},
    "set_port_attributes": {"-update"},
    "set_equivalent": {"-update"},
    "update_supply_net": {"-update"},
    "update_supply_set": {"-update"},
    "map_isolation_cell": {"-update"},
    "map_level_shifter_cell": {"-update"},
    "map_retention_cell": {"-update"},
    "map_power_switch": {"-update"},
    "upf_promote": {"-update"},
    "upf_demote": {"-update"},
}

_OVERLAP = {
    (cmd, opt)
    for cmd, opts in _MODELED_OPTIONS.items()
    for opt in opts
    if opt in _ACCEPTED_UNMODELED_OPTIONS.get(cmd, set())
}
if _OVERLAP:
    raise ValueError(
        "option(s) classified both MODELED and ACCEPTED_UNMODELED: "
        f"{sorted(_OVERLAP)}")

#: ``(command, option) -> MODELED | ACCEPTED_UNMODELED`` for every option the
#: grammar accepts. Coverage against ``builder._LEGAL_OPTIONS`` is enforced by
#: tests/test_option_contract.py so the two tables cannot drift.
OPTION_SUPPORT: Dict[Tuple[str, str], str] = {
    (cmd, opt): MODELED
    for cmd, opts in _MODELED_OPTIONS.items()
    for opt in opts
}
OPTION_SUPPORT.update({
    (cmd, opt): ACCEPTED_UNMODELED
    for cmd, opts in _ACCEPTED_UNMODELED_OPTIONS.items()
    for opt in opts
})

#: Why each remaining accepted-but-unmodeled pair is not modeled.
#:
#: ``-update`` is a redefinition policy: it tells the tool to merge into an
#: object that already exists instead of treating the declaration as a new one
#: (and, in a strict tool, erroring on the redefinition). This builder applies
#: declarations in load order and implements no merge policy at all -
#: ``create_power_domain PD -update`` and a plain re-declaration of ``PD`` take
#: exactly the same path - so reading the flag could not change the model. It
#: stays unmodeled and is surfaced as UNSUPPORTED rather than pretended to be
#: honored. If a merge policy is ever implemented, this reason no longer holds
#: and the pair must move to MODELED.
_UPDATE_JUSTIFICATION = (
    "-update selects merge/redefinition policy for an existing object; the "
    "builder applies declarations in load order with no merge policy, so the "
    "flag cannot change the model."
)

JUSTIFICATION: Dict[Tuple[str, str], str] = {
    (cmd, opt): _UPDATE_JUSTIFICATION
    for cmd, opts in _ACCEPTED_UNMODELED_OPTIONS.items()
    for opt in opts
}


def option_status(command: str, option: str) -> str:
    """Classify an accepted option; unknown pairs are ACCEPTED_UNMODELED.

    Never defaults to MODELED: claiming an option is modeled without evidence
    is exactly the silent information loss this contract exists to prevent.
    """
    return OPTION_SUPPORT.get((command, option), ACCEPTED_UNMODELED)


def justification(command: str, option: str) -> str:
    """Why ``(command, option)`` is accepted but unmodeled ('' if modeled)."""
    return JUSTIFICATION.get((command, option), "")


__all__ = [
    "MODELED",
    "ACCEPTED_UNMODELED",
    "OPTION_SUPPORT",
    "JUSTIFICATION",
    "option_status",
    "justification",
]
