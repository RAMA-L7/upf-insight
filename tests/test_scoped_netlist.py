"""Scope-aware netlist parsing - repeated block instances must not collide.

The flat ``DesignContext`` view keys instances by bare name, so two instances
of the same block under different parents overwrite each other. These tests
pin the scope-qualified views added on top of it, while also proving the flat
API and the old flat JSON snapshot keep working unchanged.
"""

from __future__ import annotations

import json

from upf_insight.engine.design.design_context import DesignContext
from upf_insight.engine.design.netlist_parser import parse_verilog_text

SOC_V = """
module soc (
    input clk,
    input [7:0] data_in,
    output [7:0] data_out
);
    wire [7:0] cpu_q;
    wire [7:0] io_q;
    cpu_block u_cpu (
        .clk(clk),
        .din(data_in),
        .dout(cpu_q)
    );
    io_block u_io (
        .clk(clk),
        .din(cpu_q),
        .dout(io_q)
    );
    assign data_out = io_q;
endmodule

module cpu_block (
    input clk,
    input [7:0] din,
    output [7:0] dout
);
    wire [7:0] state;
    alu_unit u_alu (
        .clk(clk),
        .din(din),
        .dout(state)
    );
    alu_unit u_alu2 (
        .clk(clk),
        .din(state),
        .dout(dout)
    );
endmodule

module io_block (
    input clk,
    input [7:0] din,
    output [7:0] dout
);
    wire [7:0] state;
    alu_unit u_alu (
        .clk(clk),
        .din(din),
        .dout(dout)
    );
endmodule

module alu_unit (
    input clk,
    input [7:0] din,
    output [7:0] dout
);
    reg [7:0] state;
    always @(posedge clk) state <= din;
    assign dout = state;

    dff u_reg (
        .clk(clk),
        .d(state),
        .q()
    );
endmodule

module dff (
    input clk,
    input d,
    output q
);
    reg qi;
    always @(posedge clk) q <= qi;
endmodule
"""


def _parse():
    return parse_verilog_text(SOC_V)


def test_repeated_submodule_instances_are_distinct():
    context, issues = _parse()
    assert not issues
    assert "soc/u_cpu/u_alu" in context.scoped_instances
    assert "soc/u_io/u_alu" in context.scoped_instances
    assert context.scoped_instances["soc/u_cpu/u_alu"].module == "alu_unit"
    assert context.scoped_instances["soc/u_io/u_alu"].module == "alu_unit"
    assert context.scoped_instances["soc/u_cpu/u_alu"] is not \
        context.scoped_instances["soc/u_io/u_alu"]
    # sequential content of alu_unit is detected on both scoped entries
    assert context.scoped_instances["soc/u_cpu/u_alu"].sequential
    assert context.scoped_instances["soc/u_io/u_alu"].sequential
    # The flat view keeps its single colliding entry (backward compatible).
    assert "u_alu" in context.instances


def test_resolve_finds_child_and_falls_back_to_a_parent():
    context, _ = _parse()
    # exact child of the given scope
    assert context.resolve("soc/u_cpu/u_alu", "u_reg") == "soc/u_cpu/u_alu/u_reg"
    # not a child of u_alu, but a sibling under the parent scope
    assert context.resolve("soc/u_cpu/u_alu", "u_alu2") == "soc/u_cpu/u_alu2"
    # walks all the way up to the root scope
    assert context.resolve("soc/u_cpu/u_alu", "u_io") == "soc/u_io"
    # root scope resolves directly
    assert context.resolve("soc", "u_cpu") == "soc/u_cpu"
    # unknown names stay unknown
    assert context.resolve("soc/u_cpu/u_alu", "nope") is None


def test_children_are_path_keyed():
    context, _ = _parse()
    assert sorted(context.children["soc"]) == ["u_cpu", "u_io"]
    assert sorted(context.children["soc/u_cpu"]) == ["u_alu", "u_alu2"]
    assert sorted(context.children["soc/u_io"]) == ["u_alu"]
    assert sorted(context.children["soc/u_cpu/u_alu"]) == ["u_reg"]


def test_ports_by_module_includes_non_root_modules():
    context, _ = _parse()
    assert "cpu_block" in context.ports_by_module
    assert "alu_unit" in context.ports_by_module
    assert "clk" in context.ports_by_module["cpu_block"]
    assert "din" in context.ports_by_module["cpu_block"]
    assert "din[0]" in context.ports_by_module["cpu_block"]
    assert "data_in" in context.ports_by_module["soc"]
    # root flat view still only holds root ports
    assert "din" not in context.ports


def test_scoped_signals_keep_names_reused_in_two_blocks():
    context, _ = _parse()
    assert "state" in context.scoped_signals["soc/u_cpu"]
    assert "state" in context.scoped_signals["soc/u_io"]
    assert "state" in context.scoped_signals["soc/u_cpu/u_alu"]
    assert "state" in context.scoped_signals["soc/u_io/u_alu"]
    # flat view is unchanged: one collided entry for the reused name
    assert "state" in context.signals
    # the hierarchical name is reachable through has_signal
    assert context.has_signal("soc/u_cpu/u_alu/state")


def test_scoped_paths_resolve_in_has_instance_and_domain_instances():
    context, _ = _parse()
    assert context.has_instance("soc/u_cpu/u_alu")
    insts = context.domain_instances(["soc/u_cpu/u_alu"])
    assert len(insts) == 1
    assert insts[0].module == "alu_unit"
    # UPF-style path without the root prefix also resolves
    assert context.has_instance("u_cpu/u_alu")
    insts = context.domain_instances(["u_cpu/u_alu"])
    assert [i.module for i in insts] == ["alu_unit"]
    # bare names keep resolving through the flat map
    assert context.has_instance("u_alu")


def test_old_flat_json_still_loads():
    data = {
        "instances": {"u1": {"module": "core", "sequential": True}},
        "ports": ["clk", "rst"],
        "signals": {"bus": {"driver": "u1", "receivers": []}},
        "pg_pins": {"core": ["VDD", "VSS"]},
    }
    context = DesignContext.from_dict(data)
    assert context.has_instance("u1")
    assert not context.has_instance("nope")
    assert context.has_signal("clk")
    assert context.has_signal("bus")
    assert context.domain_instances(["u1"])[0].module == "core"
    assert context.scoped_instances == {}
    assert context.resolve("", "u1") == "u1"
    # a flat context still serializes with exactly the old keys
    assert set(context.to_dict()) == {"instances", "ports", "signals", "pg_pins"}


def test_scoped_json_round_trip():
    context, _ = _parse()
    again = DesignContext.from_dict(context.to_dict())
    assert again == context


def test_parse_is_deterministic():
    first, _ = _parse()
    second, _ = _parse()
    assert first == second
    assert json.dumps(first.to_dict(), sort_keys=True) == \
        json.dumps(second.to_dict(), sort_keys=True)


def test_recursive_module_does_not_recurse_forever():
    text = """
    module rec (input clk, output q);
        rec u_inner (.clk(clk), .q(q));
    endmodule
    """
    context, issues = parse_verilog_text(text)
    # the instance is recorded once, then expansion is cut
    assert "rec/u_inner" in context.scoped_instances
    assert all(path.count("/") <= 1 for path in context.scoped_instances)
    assert any("recursive" in issue["message"] for issue in issues)
