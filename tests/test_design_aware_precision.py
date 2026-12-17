"""Design-aware precision: block-scoped element resolution and aggregation.

Hermetic ``DesignContext`` snapshots (no external RTL) pin the two behaviors
that made block UPFs noisy against whole-core RTL:

- **UPF-080** resolves a domain element from the domain's own scope first
  (child -> parent), then bare/flat, then by relative suffix - and still
  reports an element that genuinely is absent, or whose parent path is wrong
  but whose leaf happens to exist elsewhere.
- **UPF-083** aggregates retention coverage gaps into one finding per
  (domain, reason) with a count and example instances; a fully covered domain
  stays silent, and duplicate elements never inflate the count.
"""

from __future__ import annotations

from upf_insight.engine.design.design_context import DesignContext
from upf_insight.engine.engine import validate_records
from upf_insight.preprocess.upf_preprocess import preprocess

# A small block hierarchy: the block UPF is written relative to
# ``soc_top/core`` while the design context is rooted at ``soc_top``.
BLOCK_DESIGN = DesignContext.from_dict({
    "instances": {
        # Flat view: leaf names as an old flat snapshot would record them.
        "fs1fs2Reg": {"module": "PipeLineReg", "sequential": True},
        "lane_inst": {"module": "IssueLane", "sequential": True},
        "u_comb": {"module": "mux2", "sequential": False},
    },
    "scoped_instances": {
        "soc_top": {"module": "soc_top", "sequential": False},
        "soc_top/core": {"module": "core", "sequential": False},
        "soc_top/core/fs1fs2": {"module": "Fetch1Fetch2", "sequential": False},
        "soc_top/core/fs1fs2/PIPEREG/fs1fs2Reg":
            {"module": "PipeLineReg", "sequential": True},
        "soc_top/core/issueq": {"module": "IssueQueuePartition", "sequential": False},
        "soc_top/core/issueq/ISSUE_LANE/lane_inst":
            {"module": "IssueLane", "sequential": True},
        "soc_top/core/exePipe3": {"module": "ExecutionPipe", "sequential": False},
    },
    "children": {
        "soc_top": ["core"],
        "soc_top/core": ["fs1fs2", "issueq", "exePipe3"],
        "soc_top/core/fs1fs2": ["PIPEREG"],
        "soc_top/core/fs1fs2/PIPEREG": ["fs1fs2Reg"],
        "soc_top/core/issueq": ["ISSUE_LANE"],
        "soc_top/core/issueq/ISSUE_LANE": ["lane_inst"],
    },
    "ports": ["clk", "ctrl", "vdd", "vss", "save", "restore"],
    "pg_pins": {},
})

# A flat design with four sequential instances and one combinational cell.
RETENTION_DESIGN = DesignContext.from_dict({
    "instances": {
        "u_seq1": {"module": "dff_a", "sequential": True},
        "u_seq2": {"module": "dff_a", "sequential": True},
        "u_seq3": {"module": "dff_b", "sequential": True},
        "u_seq4": {"module": "dff_b", "sequential": True},
        "u_comb": {"module": "mux2", "sequential": False},
    },
    "ports": ["clk", "ctrl", "vdd", "save", "restore"],
    "signals": {},
    "pg_pins": {},
})


def _validate(upf_text: str, design: DesignContext):
    return validate_records(preprocess(upf_text, file="block.upf"), design=design)


def _by_rule(result, code: str):
    return [f for f in result.check.findings if f.rule == code]


def _messages(result, code: str):
    return [f.message for f in _by_rule(result, code)]


# ---------------------------------------------------------------------------
# UPF-080: block-scoped element resolution
# ---------------------------------------------------------------------------

_SCOPED_UPF = """
    upf_version 3.0
    set_design_top soc_top
    set_scope soc_top/core
    create_power_domain PD_CORE -elements {fs1fs2/PIPEREG[1].fs1fs2Reg}
"""


def test_element_relative_to_block_scope_resolves():
    """The element is relative to the block scope, not the design root."""
    res = _validate(_SCOPED_UPF, BLOCK_DESIGN)
    assert not _by_rule(res, "UPF-080"), _messages(res, "UPF-080")


def test_element_relative_to_block_scope_resolves_by_suffix():
    """Without the block scope set, the longest relative suffix still finds it."""
    upf = """
        upf_version 3.0
        set_design_top soc_top
        create_power_domain PD_CORE -elements {issueq/ISSUE_LANE[3].lane_inst}
    """
    res = _validate(upf, BLOCK_DESIGN)
    assert not _by_rule(res, "UPF-080"), _messages(res, "UPF-080")


def test_truly_absent_instance_still_reports_upf080():
    upf = """
        upf_version 3.0
        set_design_top soc_top
        set_scope soc_top/core
        create_power_domain PD_CORE -elements {fs1fs2/PIPEREG[9].ghostReg}
    """
    res = _validate(upf, BLOCK_DESIGN)
    msgs = _messages(res, "UPF-080")
    assert len(msgs) == 1, msgs
    assert "fs1fs2/PIPEREG[9].ghostReg" in msgs[0]
    assert "does not exist" in msgs[0]


def test_suffix_matching_never_reduces_to_the_bare_leaf():
    """A wrong parent path is not excused because the leaf exists elsewhere."""
    upf = """
        upf_version 3.0
        set_design_top soc_top
        set_scope soc_top/core
        create_power_domain PD_CORE -elements {other_block/fs1fs2Reg}
    """
    res = _validate(upf, BLOCK_DESIGN)
    assert len(_by_rule(res, "UPF-080")) == 1


def test_repeated_element_reports_upf080_once():
    upf = """
        upf_version 3.0
        set_design_top soc_top
        create_power_domain PD_CORE -elements {u_ghost u_ghost}
    """
    res = _validate(upf, BLOCK_DESIGN)
    assert len(_by_rule(res, "UPF-080")) == 1


# ---------------------------------------------------------------------------
# UPF-083: retention coverage aggregation
# ---------------------------------------------------------------------------

_RET_PREAMBLE = """
    upf_version 3.0
    set_design_top top
    create_supply_port vdd -direction in
    create_supply_net vdd -resolve port
    create_supply_net vdd_sw -resolve net
    create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw -control_port ctrl
"""


def test_no_retention_strategy_is_one_advisory_per_domain():
    upf = _RET_PREAMBLE + """
        create_power_domain PD_CPU -elements {u_seq1 u_seq2 u_seq3 u_seq4 u_comb}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw
    """
    res = _validate(upf, RETENTION_DESIGN)
    msgs = _messages(res, "UPF-083")
    assert len(msgs) == 1, msgs
    assert "No retention strategy covers 4 sequential instance(s)" in msgs[0]
    # Up to three examples, then an ellipsis - never one line per instance.
    assert "u_seq1" in msgs[0] and "u_seq2" in msgs[0] and "u_seq3" in msgs[0]
    assert "u_seq4" not in msgs[0]
    assert ", ..." in msgs[0]


def test_partial_retention_is_one_finding_with_count_and_examples():
    upf = _RET_PREAMBLE + """
        create_power_domain PD_CPU -elements {u_seq1 u_seq2 u_seq3 u_seq4}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw
        set_retention ret_sub -domain PD_CPU -elements {u_seq1 u_seq2} -retention_supply vdd -save_signal {save high} -restore_signal {restore low}
    """
    res = _validate(upf, RETENTION_DESIGN)
    msgs = _messages(res, "UPF-083")
    assert len(msgs) == 1, msgs
    assert "2 sequential instance(s)" in msgs[0]
    assert "not covered" in msgs[0]
    assert "u_seq3" in msgs[0] and "u_seq4" in msgs[0]
    assert "u_seq1" not in msgs[0] and "u_seq2" not in msgs[0]


def test_fully_covered_domain_is_silent():
    upf = _RET_PREAMBLE + """
        create_power_domain PD_CPU -elements {u_seq1 u_seq2 u_seq3 u_seq4}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw
        set_retention ret_all -domain PD_CPU -retention_supply vdd -save_signal {save high} -restore_signal {restore low}
    """
    res = _validate(upf, RETENTION_DESIGN)
    assert not _by_rule(res, "UPF-083"), _messages(res, "UPF-083")


def test_duplicate_elements_do_not_inflate_the_retention_count():
    upf = _RET_PREAMBLE + """
        create_power_domain PD_CPU -elements {u_seq1 u_seq1}
        set_domain_supply_net PD_CPU -primary_power_net vdd_sw
    """
    res = _validate(upf, RETENTION_DESIGN)
    msgs = _messages(res, "UPF-083")
    assert len(msgs) == 1, msgs
    assert "covers 1 sequential instance(s)" in msgs[0]


def test_same_instance_named_by_two_elements_counts_once():
    upf = """
        upf_version 3.0
        set_design_top soc_top
        create_supply_port vdd -direction in
        create_supply_net vdd -resolve port
        create_supply_net vdd_sw -resolve net
        create_power_switch sw -input_supply_port vdd -output_supply_port vdd_sw -control_port ctrl
        set_scope soc_top/core
        create_power_domain PD_CORE -elements {fs1fs2/PIPEREG[1].fs1fs2Reg PIPEREG[1].fs1fs2Reg}
        set_domain_supply_net PD_CORE -primary_power_net vdd_sw
    """
    res = _validate(upf, BLOCK_DESIGN)
    msgs = _messages(res, "UPF-083")
    assert len(msgs) == 1, msgs
    assert "covers 1 sequential instance(s)" in msgs[0]
