"""Design-aware analysis against *real* block RTL, not just the bundled fixture.

The AnyCore RISC-V core is the external corpus that motivated the parser
hardening: parameter/macro-width buses, ``ifdef`` forests, ``always_ff`` /
``always_comb``, struct-typed ports, functions/tasks, generate loops with
labelled ``begin`` blocks, parameterized and positional instances.

The hermetic tests below mirror those constructs with small synthetic
snippets so they stay fast and offline. The integration tests at the bottom
use the real AnyCore source tree when it is present and skip cleanly when it
is not (``ANYCORE_RTL_ROOT`` overrides the default checkout path).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from upf_insight.engine.design.netlist_parser import (
    parse_verilog_text,
)
from upf_insight.engine.engine import validate

# ---------------------------------------------------------------------------
# Hermetic snippets mirroring the real AnyCore constructs
# ---------------------------------------------------------------------------

REAL_STYLE_SV = r"""
`timescale 1ns/100ps
`define WIDTH 8
`define INDEX 4

module ram_block #(
    parameter DEPTH = 16,
    parameter WIDTH = `WIDTH
) (
    input  logic              clk,
    input  logic [`INDEX-1:0]  addr_i,
    input  logic [WIDTH-1:0]   data_i,
    output logic [WIDTH-1:0]   data_o,
    input  logic              gated_i,
`ifdef BIST
    input  logic              bistEn_i,
`endif
    output logic              ready_o
);
    logic [WIDTH-1:0] mem [DEPTH-1:0];
    wire  [WIDTH-1:0] rd_data;
    assign rd_data = mem[addr_i];
    assign data_o = rd_data;
    always_ff @(posedge clk) begin
        mem[addr_i] <= data_i;
    end
    always_comb begin
        ready_o = ~gated_i;
    end
endmodule

module top (
    input  logic clk,
    input  logic [3:0] addr,
    input  logic [7:0] din,
    output logic [7:0] dout,
    output logic ready
);
    genvar part;
    generate
        for (part = 0; part < 4; part++) begin : INST_LOOP
            ram_block #(
                .DEPTH(4),
                .WIDTH(8)
            ) ram_instance (
                .clk(clk),
                .addr_i(addr),
                .data_i(din[part*8 +: 8]),
                .data_o(),
                .gated_i(1'b0),
                .ready_o()
            );
        end
    endgenerate
    assign dout = 8'b0;
    assign ready = 1'b0;
endmodule
"""


def _parse(text: str):
    return parse_verilog_text(text)


def _messages(issues) -> str:
    return "\n".join(issue["message"] for issue in issues)


# ---------------------------------------------------------------------------
# Preprocessor: directive forests and macro-width ranges
# ---------------------------------------------------------------------------

def test_ifdef_branches_and_macro_ranges_are_tolerated():
    context, issues = _parse(REAL_STYLE_SV)
    # No raw directive text leaks into port tokens.
    assert "unrecognized port token" not in _messages(issues)
    # BIST is never defined: both ifdef branches are kept (union semantics)
    # and the fallback is reported.
    assert "union semantics" in _messages(issues)
    # Macro-parameterized widths are not elaborated: base names survive.
    ports = context.ports_by_module["ram_block"]
    assert "addr_i" in ports
    assert "data_i" in ports
    assert "data_o" in ports
    assert "bistEn_i" in ports  # content of the `ifdef branch


# ---------------------------------------------------------------------------
# Preprocessor: conditional selection, macros, includes
# ---------------------------------------------------------------------------

def test_ifdef_selects_the_defined_branch():
    text = """
    `define HAVE_BIST
    module m(input clk
    `ifdef HAVE_BIST
        , input bist
    `endif
        , output q);
        assign q = clk;
    endmodule
    """
    context, issues = _parse(text)
    assert "bist" in context.ports_by_module["m"]
    assert "union semantics" not in _messages(issues)


def test_ifdef_without_the_define_drops_the_branch():
    text = """
    module m(input clk
    `ifdef HAVE_BIST
        , input bist
    `endif
        , output q);
        assign q = clk;
    endmodule
    """
    context, issues = _parse(text)
    # Unknown macro -> union keeps the branch (and reports it).
    assert "bist" in context.ports_by_module["m"]
    assert "union semantics" in _messages(issues)
    # Supplying the macro turns the conditional into a definite decision.
    context, issues = parse_verilog_text(text, defines={"HAVE_BIST": ""})
    assert "bist" in context.ports_by_module["m"]
    # An explicit empty define still counts as defined for `ifndef`.
    text2 = text.replace("`ifdef", "`ifndef")
    context, issues = parse_verilog_text(text2, defines={"HAVE_BIST": ""})
    assert "bist" not in context.ports_by_module["m"]
    assert "union semantics" not in _messages(issues)


def test_elsif_and_else_select_exactly_one_branch():
    text = """
    `define MODE_ONE
    `undef MODE_ONE
    `define MODE_TWO
    module m(input a);
    `ifdef MODE_ONE
        assign one_sig = a;
    `elsif MODE_TWO
        assign two_sig = a;
    `else
        assign other_sig = a;
    `endif
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert "two_sig" in context.signals
    assert "one_sig" not in context.signals
    assert "other_sig" not in context.signals


def test_elsif_with_unknown_first_macro_keeps_union():
    text = """
    `define MODE_TWO
    module m(input a);
    `ifdef MODE_ONE
        assign one_sig = a;
    `elsif MODE_TWO
        assign two_sig = a;
    `else
        assign other_sig = a;
    `endif
    endmodule
    """
    context, issues = _parse(text)
    assert "union semantics" in _messages(issues)
    # MODE_ONE is unknown, so the group cannot be decided: both kept.
    assert "one_sig" in context.signals
    assert "two_sig" in context.signals


def test_nested_conditionals():
    text = """
    `define OUTER
    module m(input a);
    `ifdef OUTER
        `ifdef INNER
            assign inner_sig = a;
        `else
            assign outer_only_sig = a;
        `endif
    `endif
    endmodule
    """
    # INNER unknown at that point -> union keeps both inner branches.
    context, issues = _parse(text)
    assert "inner_sig" in context.signals
    assert "outer_only_sig" in context.signals
    assert "union semantics" in _messages(issues)
    # Knowing INNER selects one branch.
    context, issues = parse_verilog_text(text, defines={"INNER": ""})
    assert "inner_sig" in context.signals
    assert "outer_only_sig" not in context.signals
    assert "union semantics" not in _messages(issues)
    # An unknown OUTER keeps the whole forest (union), reported once.
    text_no_outer = text.replace("`define OUTER\n", "")
    context, issues = _parse(text_no_outer)
    assert "inner_sig" in context.signals
    assert "union semantics" in _messages(issues)


def test_forward_define_is_used_and_reported():
    text = """
    module m(input a);
    `ifdef LATER_FLAG
        assign flagged = a;
    `endif
    endmodule
    `define LATER_FLAG
    """
    context, issues = _parse(text)
    assert "flagged" in context.signals
    assert "defined later in the source" in _messages(issues)


def test_object_like_macros_are_expanded():
    text = """
    `define LEAF leaf
    `define PORT_IN d
    module leaf(input d, output q);
        assign q = d;
    endmodule
    module top(input x, output y);
        `LEAF u0 (.`PORT_IN(x), .q(y));
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.instances["u0"].module == "leaf"
    assert context.signals["x"]["receivers"] == ["u0"]
    assert context.signals["y"]["driver"] == "u0"


def test_multiline_define_with_continuation():
    text = """
    `define TWO_PORTS \\
        input a, \\
        output b
    module m(`TWO_PORTS);
        assign b = a;
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert set(context.ports_by_module["m"]) == {"a", "b"}


def test_function_like_macro_stays_unexpanded_and_is_reported():
    text = """
    `define MK(x) x
    module m(input a, output b);
        assign b = `MK(a);
    endmodule
    """
    context, issues = _parse(text)
    assert "unexpanded macro" in _messages(issues)
    assert "b" in context.signals


def test_self_referential_macro_is_bounded():
    text = """
    `define LOOP `LOOP
    module m(input a);
        assign x = `LOOP;
    endmodule
    """
    context, issues = _parse(text)
    assert "m" in context.ports_by_module
    assert "unexpanded macro" in _messages(issues)


def test_include_is_expanded_relative_to_the_including_file(tmp_path):
    (tmp_path / "defs.vh").write_text(
        "`define WIDTH 8\nmodule included_mod(input a);\nendmodule\n",
        encoding="utf-8")
    top = tmp_path / "top.sv"
    top.write_text(
        '`include "defs.vh"\n'
        "module top(input x);\n"
        "    included_mod u0 (.a(x));\n"
        "endmodule\n", encoding="utf-8")
    from upf_insight.engine.design.netlist_parser import parse_verilog
    context, issues = parse_verilog(str(top))
    assert "included_mod" in context.ports_by_module
    assert context.instances["u0"].module == "included_mod"
    assert not any("include" in issue["message"] for issue in issues)


def test_text_parsing_include_needs_include_dirs(tmp_path):
    (tmp_path / "defs.vh").write_text(
        "module inc_mod(input a);\nendmodule\n", encoding="utf-8")
    text = ('`include "defs.vh"\n'
            "module top(input x);\n"
            "    inc_mod u0 (.a(x));\n"
            "endmodule\n")
    context, issues = _parse(text)
    assert "inc_mod" not in context.ports_by_module
    assert any("include" in issue["message"] for issue in issues)
    context, issues = parse_verilog_text(text, include_dirs=[str(tmp_path)])
    assert "inc_mod" in context.ports_by_module
    assert context.instances["u0"].module == "inc_mod"


def test_include_cannot_read_outside_the_allowed_directories(tmp_path):
    (tmp_path / "secret.vh").write_text(
        "module secret_mod(input a);\nendmodule\n", encoding="utf-8")
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    top = rtl / "top.sv"
    top.write_text('`include "../secret.vh"\n'
                   "module top(input x);\nendmodule\n", encoding="utf-8")
    from upf_insight.engine.design.netlist_parser import parse_verilog
    context, issues = parse_verilog(str(top))
    assert "secret_mod" not in context.ports_by_module
    assert any("include" in issue["message"] for issue in issues)


def test_include_cycle_is_bounded_and_reported(tmp_path):
    (tmp_path / "a.vh").write_text(
        '`include "b.vh"\n`define FROM_A 1\n', encoding="utf-8")
    (tmp_path / "b.vh").write_text(
        '`include "a.vh"\n`define FROM_B 1\n', encoding="utf-8")
    top = tmp_path / "top.sv"
    top.write_text('`include "a.vh"\n'
                   "module top(input x);\nendmodule\n", encoding="utf-8")
    from upf_insight.engine.design.netlist_parser import parse_verilog
    context, issues = parse_verilog(str(top))
    assert "top" in context.ports_by_module
    assert any("include" in issue["message"] for issue in issues)


def test_parse_of_real_constructs_is_deterministic():
    first_ctx, first_issues = _parse(REAL_STYLE_SV)
    second_ctx, second_issues = _parse(REAL_STYLE_SV)
    assert first_ctx == second_ctx
    assert first_issues == second_issues


# ---------------------------------------------------------------------------
# Generate blocks, parameterized instances and scope resolution
# ---------------------------------------------------------------------------

def test_generate_label_becomes_a_scope_and_instances_are_kept():
    context, issues = _parse(REAL_STYLE_SV)
    path = "top/INST_LOOP/ram_instance"
    assert path in context.scoped_instances
    assert context.scoped_instances[path].module == "ram_block"
    # UPF writes generate arrays with dots and indices; both normalize away.
    assert context.has_instance("INST_LOOP[0].ram_instance")
    assert context.has_instance("top/INST_LOOP[3].ram_instance")
    assert context.resolve("top/INST_LOOP", "ram_instance") == path
    assert "INST_LOOP" in context.children["top"]
    assert "ram_instance" in context.children["top/INST_LOOP"]
    # Loops are not unrolled: that limitation is stated, not hidden.
    assert "generate block" in _messages(issues)


def test_parameterized_instance_records_its_module():
    context, _issues = _parse(REAL_STYLE_SV)
    assert context.instances["ram_instance"].module == "ram_block"


# ---------------------------------------------------------------------------
# always_ff / always_comb sequential detection
# ---------------------------------------------------------------------------

def test_always_ff_is_sequential_but_always_comb_is_not():
    text = """
    module seq_block(input clk, input d, output q);
        always_ff @(posedge clk) q <= d;
    endmodule
    module comb_block(input a, output y);
        always_comb y = ~a;
    endmodule
    module top(input clk, input d, input a, output q, output y);
        seq_block  u_seq  (.clk(clk), .d(d), .q(q));
        comb_block u_comb (.a(a), .y(y));
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.instances["u_seq"].sequential is True
    assert context.instances["u_comb"].sequential is False
    assert context.scoped_instances["top/u_seq"].sequential is True
    assert context.scoped_instances["top/u_comb"].sequential is False


# ---------------------------------------------------------------------------
# Functions and tasks must not leak into the structural model
# ---------------------------------------------------------------------------

def test_function_and_task_bodies_do_not_become_ports_or_nets():
    text = """
    module fn_top(input clk, output q);
        function automatic [3:0] add_one(input [3:0] x);
            reg [3:0] tmp;
            tmp = x + 1;
            add_one = tmp;
        endfunction
        task automatic drive(input [3:0] v);
            q = v[0];
        endtask
        assign q = clk;
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert set(context.ports) == {"clk", "q"}
    assert "tmp" not in context.signals
    assert "x" not in context.signals


# ---------------------------------------------------------------------------
# Non-structural compilation units are reported, never silently dropped
# ---------------------------------------------------------------------------

def test_package_interface_and_program_are_reported():
    text = """
    package pkg;
        typedef struct packed { logic [7:0] a; } word_t;
    endpackage
    interface bus_if;
        logic clk;
    endinterface
    program test_prog;
        initial begin end
    endprogram
    module m(input clk);
    endmodule
    """
    context, issues = _parse(text)
    messages = _messages(issues)
    assert "package 'pkg'" in messages
    assert "interface 'bus_if'" in messages
    assert "program 'test_prog'" in messages
    assert "m" in context.ports_by_module


# ---------------------------------------------------------------------------
# Struct-typed ports and member references
# ---------------------------------------------------------------------------

def test_struct_typed_port_and_dotted_member_connection():
    text = """
    module pkt(
        input  exceptionPkt instException_i,
        input  logic [7:0]  immed_i,
        output logic [7:0]  o
    );
        assign o = instException_i.immed;
    endmodule

    module top(
        input  exceptionPkt pkt_i,
        output logic [7:0] q
    );
        pkt u_pkt (
            .instException_i(pkt_i),
            .immed_i(pkt_i.immed),
            .o(q)
        );
    endmodule
    """
    context, _issues = _parse(text)
    # Struct-typed header port: the name is kept, the type is not modeled.
    assert "instException_i" in context.ports_by_module["pkt"]
    # A dotted member reference is preserved as a signal and its base resolves.
    assert "pkt_i.immed" in context.signals
    assert context.has_signal("pkt_i.immed")
    assert context.has_signal("pkt_i")
    assert context.has_signal("instException_i")


# ---------------------------------------------------------------------------
# Positional connections, instance arrays, initializers, concatenations
# ---------------------------------------------------------------------------

def test_positional_connections_resolve_against_child_port_order():
    text = """
    module child(input a, output b, input c);
        assign b = a & c;
    endmodule
    module top(input x, input y, output z);
        child u0 (x, z, y);
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.signals["x"]["receivers"] == ["u0"]
    assert context.signals["z"]["driver"] == "u0"
    assert context.signals["y"]["receivers"] == ["u0"]


def test_implicit_port_connections_expand_against_child_ports():
    text = """
    module child(input a, input b, output c);
    endmodule
    module top(input a, input b, output c);
        child u0 (.*);
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.signals["a"]["receivers"] == ["u0"]
    assert context.signals["b"]["receivers"] == ["u0"]
    assert context.signals["c"]["driver"] == "u0"


def test_implicit_connections_keep_explicit_ones():
    text = """
    module child(input a, input b, output c);
    endmodule
    module top(input x, input b, output c);
        child u0 (.a(x), .*);
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.signals["x"]["receivers"] == ["u0"]
    assert context.signals["b"]["receivers"] == ["u0"]
    assert context.signals["c"]["driver"] == "u0"


def test_implicit_connections_on_unknown_module_are_reported():
    text = """
    module top(input a);
        mystery u0 (.*);
    endmodule
    """
    context, issues = _parse(text)
    assert context.instances["u0"].module == "mystery"
    assert "'.*'" in _messages(issues)


def test_instance_array_and_attribute_prefix_are_parsed():
    text = """
    module leaf(input a);
    endmodule
    module top(input x);
        (* keep = "true" *) leaf u_arr [3:0] (.a(x));
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.instances["u_arr"].module == "leaf"
    assert "top/u_arr" in context.scoped_instances


def test_net_initializers_do_not_rename_the_declared_net():
    text = """
    module m(input b, input c, output [7:0] o);
        wire [7:0] a = b;
        wire d = c, e = b;
        assign o = a;
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    for name in ("a", "d", "e", "o"):
        assert name in context.signals
    # The initializer expressions are not mistaken for declared nets.
    assert "b" not in context.signals
    assert "c" not in context.signals


def test_concatenated_assign_targets_are_all_recorded():
    text = """
    module m(input [3:0] a, input [3:0] b, output carry, output [3:0] sum);
        assign {carry, sum} = a + b;
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.signals["carry"]["driver"] == "assign"
    assert context.signals["sum"]["driver"] == "assign"


def test_connection_expressions_do_not_pollute_the_signal_map():
    text = """
    module leaf(input [7:0] p, output [7:0] q);
        assign q = p;
    endmodule
    module top(input [7:0] a, input [7:0] b, output [7:0] o);
        leaf u0 (.p({a, b}), .q(o));
        leaf u1 (.p(1'b0), .q());
    endmodule
    """
    context, issues = _parse(text)
    assert not issues, issues
    assert context.signals["a"]["receivers"] == ["u0"]
    assert context.signals["b"]["receivers"] == ["u0"]
    assert context.signals["o"]["driver"] == "u0"
    assert "1'b0" not in context.signals
    assert "{a, b}" not in context.signals


# ---------------------------------------------------------------------------
# Real corpus (optional): AnyCore RISC-V core
# ---------------------------------------------------------------------------

CORPUS_ROOT = Path(os.environ.get(
    "ANYCORE_RTL_ROOT", r"C:\tmp\opencode\anycore-full"))
ANYCORE_UPF = Path(os.environ.get(
    "ANYCORE_UPF", r"D:\upf-bench\anycore-riscv-src\power_spec\RamPartitionedAL.upf"))


def _concat_flist_sources(root: Path) -> str:
    """Concatenate the sources listed in ``flist`` that exist on disk."""
    flist = root / "flist"
    entries = [line.strip() for line in flist.read_text(encoding="utf-8",
                                                        errors="replace").splitlines()]
    chunks = []
    for entry in entries:
        if not entry or entry.startswith("#"):
            continue
        path = root / entry.lstrip("./")
        if not path.is_file():
            continue
        chunks.append(f"// >>> FILE: {entry}\n")
        chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        chunks.append("\n")
    return "".join(chunks)


@pytest.fixture(scope="module")
def anycore_text() -> str:
    if not (CORPUS_ROOT / "flist").is_file():
        pytest.skip(f"AnyCore RTL corpus not present at {CORPUS_ROOT}")
    return _concat_flist_sources(CORPUS_ROOT)


@pytest.fixture(scope="module")
def anycore_context(anycore_text):
    return parse_verilog_text(anycore_text)


def test_anycore_real_rtl_parses_without_crash(anycore_context):
    context, issues = anycore_context
    # Structure is recovered at scale: hundreds of instances/scopes.
    assert len(context.instances) > 100
    assert len(context.scoped_instances) > 200
    assert len(context.ports_by_module) > 100
    # Generate-loop instances are found under their labelled block scope.
    assert context.has_instance("INST_LOOP[0].ram_instance")
    # Non-root block ports are reachable through the port index.
    assert context.has_signal("partitionGated_i[0]")
    # Remaining issues are honest aggregate/support notes or duplicate
    # module definitions from `ifdef branches - never per-token noise.
    for issue in issues:
        if issue["line"] is not None:
            assert "duplicate module" in issue["message"], issue


def test_anycore_upf_design_aware_validation(anycore_text, tmp_path):
    if not ANYCORE_UPF.is_file():
        pytest.skip(f"AnyCore UPF not present at {ANYCORE_UPF}")
    netlist = tmp_path / "anycore.sv"
    netlist.write_text(anycore_text, encoding="utf-8")
    result = validate([str(ANYCORE_UPF)], netlist=str(netlist))
    # The netlist must actually activate the design-aware layer.
    assert result.design_coverage.status != "INSUFFICIENT_CONTEXT"
    assert result.support.statuses["NETLIST_REQUIRED"] == 0
    assert result.readiness.mode == "DESIGN_AWARE"
    # The generate-array element from the UPF resolves to a real instance.
    missing = [f.message for f in result.check.findings
               if f.rule == "UPF-080" and "INST_LOOP[0].ram_instance" in f.message]
    assert not missing, missing
