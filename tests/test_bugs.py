"""Planting bugs: the right places, and nothing else."""

import pytest

from mutant_rtl import MutantError
from mutant_rtl.bugs import find


@pytest.fixture
def plant(tmp_path):
    def run(text, **options):
        path = tmp_path / "m.v"
        path.write_text(text)
        return find(path, **options)

    return run


def changes(bugs):
    return {(b.old, b.new) for b in bugs}


def module(body, ports="input clk, input [3:0] a, b, output reg [3:0] y, output z"):
    return f"module m({ports});\n{body}\nendmodule\n"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("a == b", {("==", "!=")}),
        ("a < b", {("<", "<=")}),
        ("a >= b", {(">=", ">")}),
        ("a && b", {("&&", "||")}),
        ("a + b", {("+", "-")}),
        ("!a", {("!", "")}),
        ("a ? b : a", {("b : a", "a : b")}),
        ("a == 4'd7", {("==", "!="), ("4'd7", "4'd8")}),
        ("a == 4'hf", {("==", "!="), ("4'hf", "4'he")}),
        ("a == 3'b011", {("==", "!="), ("3'b011", "3'b100")}),
        ("4'bxx01", set()),
        ("{2{a[1]}}", set()),
        ("$signed(a) >>> 1", {(">>>", ">>"), ("1", "2")}),
    ],
)
def test_expressions(plant, expression, expected):
    assert changes(plant(module(f"assign z = {expression};"))) == expected


def test_only_clocked_assignments_are_dropped(plant):
    clocked = plant(module("always @(posedge clk) y <= a;"))
    assert changes(clocked) == {("y <= a;", ";")}
    assert plant(module("always @(*) y = a;")) == []


def test_conditions_get_stuck(plant):
    assert changes(plant(module("always @(*) if (a[0]) y = a; else y = b;"))) == {
        ("a[0]", "1'b1"),
        ("a[0]", "1'b0"),
    }


def test_sizes_loops_parameters_and_test_code_are_left_alone(plant):
    text = """
    parameter W = 3 + 1;
    localparam X = W - 1;
    reg [W+1:0] q;
    integer i;
    initial q = 1 + 2;
    always @(*) for (i = 0; i < 4; i = i + 1) y[i] = a[i+0];
    genvar g;
    generate if (W > 2) begin assign z = a[0]; end endgenerate
    """
    assert plant(module(text)) == []


def test_macros_and_untaken_branches_are_left_alone(plant):
    text = "`define SUM(p, q) (p + q)\n" + module(
        "`ifdef FAST\nassign z = a == b;\n`else\nassign z = `SUM(a, b) - a;\n`endif"
    )
    assert changes(plant(text)) == {("-", "+")}
    assert changes(plant(text, defines=["FAST"])) == {("==", "!=")}


def test_positions_survive_accents(plant):
    (bug,) = plant(module("/* é è */ assign z = a & b; // ü"))
    data = module("/* é è */ assign z = a & b; // ü").encode()
    assert bug.apply(data).decode() == module("/* é è */ assign z = a | b; // ü")
    assert bug.changed_line() == "/* é è */ assign z = a | b; // ü"
    assert bug.line == 2


def test_every_bug_changes_the_file_and_still_parses(plant, tmp_path):
    text = module(
        "reg [3:0] c;\nalways @(posedge clk) begin\n  if (a > b) c <= c + 1;\n"
        "  else case (a)\n    4'd1: c <= a ^ b;\n    default: c <= ~c;\n  endcase\nend\nassign z = |c;"
    )
    bugs = plant(text)
    assert len(bugs) == len({(b.start, b.end, b.new) for b in bugs}) > 8
    for bug in bugs:
        changed = tmp_path / "changed.v"
        changed.write_bytes(bug.apply(text.encode()))
        assert changed.read_text() != text
        find(changed)


def test_a_broken_file_is_refused(plant):
    with pytest.raises(MutantError, match=r"m\.v:2: this file does not parse"):
        plant("module m;\nassign = 3;\nendmodule\n")
