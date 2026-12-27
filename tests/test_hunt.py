"""The whole job on small designs, with the real simulator and the real Yosys."""

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from mutant_rtl.bugs import Bug, find
from mutant_rtl.cli import main
from mutant_rtl.hunt import _differs, _write_test, hunt
from mutant_rtl.prove import Prover
from mutant_rtl.simulate import CAUGHT, MISSED, Bench

EXAMPLES = Path(__file__).parent.parent / "examples"
needs_tools = pytest.mark.skipif(
    not all(map(shutil.which, ("iverilog", "vvp", "yosys"))), reason="needs Icarus Verilog and Yosys"
)
pytestmark = needs_tools


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def write(**files):
        for name, text in files.items():
            Path(f"{name}.v").write_text(text)

    return write


def result():
    return json.loads(Path("mutant-rtl-out/report.json").read_text())


def simulate(*files):
    subprocess.run(["iverilog", "-g2012", "-o", "sim", *files], check=True)
    return subprocess.run(["vvp", "-n", "sim"], capture_output=True, text=True, check=True).stdout


def weak_bench(top, ports, drive):
    """A testbench that runs the design and checks nothing."""
    regs = "".join(f"reg [{w - 1}:0] {n} = 0;\n" for n, w in ports.items())
    wires = ", ".join(f".{n}({n})" for n in ports)
    body = f'initial begin {drive} $display("done"); $finish; end'
    return f"module tb;\n{regs}{top} dut({wires});\n{body}\nendmodule\n"


@pytest.fixture
def fifo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("fifo.v", "fifo_tb.v"):
        shutil.copy(EXAMPLES / name, name)


def test_the_example(fifo, capsys):
    assert main(["fifo.v", "--tb", "fifo_tb.v"]) == 0
    shown = capsys.readouterr().out
    found = result()
    assert found["planted"] == found["caught"] + len(found["missed"])
    assert found["harmless"] == 1
    assert found["score_with_tests"] == 100
    assert "assign empty = (count == 1);" in shown


def test_each_written_test_passes_on_the_design_and_fails_on_its_bug(fifo):
    main(["fifo.v", "--tb", "fifo_tb.v"])
    original = Path("fifo.v").read_text()
    missed = [m for m in result()["missed"] if m["test"]]
    assert missed
    for item in missed:
        test = f"mutant-rtl-out/{item['test']}"
        assert "PASS" in simulate("fifo.v", test)
        lines = original.splitlines(keepends=True)
        lines[item["line"] - 1] = lines[item["line"] - 1].replace(item["old"], item["new"], 1)
        Path("buggy.v").write_text("".join(lines))
        assert "FAIL" in simulate("buggy.v", test)


def test_the_project_is_left_as_it_was(fifo):
    before = {p.name: p.read_bytes() for p in Path().iterdir()}
    main(["fifo.v", "--tb", "fifo_tb.v"])
    after = {p.name: p.read_bytes() for p in Path().iterdir() if p.is_file()}
    assert after == before


def test_design_with_latches_and_a_slow_reset(project):
    """Yosys cannot follow latches, so the test has to come from random inputs."""
    project(
        hold="module hold(input en, rst_n, input [3:0] d, output reg [3:0] q);\n"
        "always @(*) if (!rst_n) q = 0; else if (en) q = d ^ 4'd5;\nendmodule\n",
        tb=weak_bench("hold", {"en": 1, "rst_n": 1, "d": 4}, "#1"),
    )
    main(["hold.v", "--tb", "tb.v"])
    assert (result()["score"], result()["score_with_tests"]) == (0, 100)


def test_a_design_that_yosys_cannot_read_still_gets_a_list(project, capsys):
    project(
        odd="module odd(input c, a, output reg y);\nalways @(posedge c or a) y <= !a;\nendmodule\n",
        tb=weak_bench("odd", {"c": 1, "a": 1}, "#1"),
    )
    assert main(["odd.v", "--tb", "tb.v"]) == 0
    assert "No tests could be written" in capsys.readouterr().out
    assert result()["score"] == 0


def test_two_files_and_a_file_without_bugs(project):
    project(
        leaf="module leaf(input a, output y);\nassign y = !a;\nendmodule\n",
        lib="module lib(input a, output y);\nassign y = !a;\nendmodule\n",
        root="module root(input a, output y, z);\nleaf l(a, y);\nlib k(.a(a & y), .y(z));\nendmodule\n",
        tb=weak_bench("root", {"a": 1}, "#1"),
    )
    main(["root.v", "leaf.v", "--lib", "lib.v", "--tb", "tb.v"])
    assert {m["file"] for m in result()["missed"]} == {"root.v", "leaf.v"}
    assert result()["score_with_tests"] == 100


def test_min_score_sets_the_exit_code(fifo):
    assert main(["fifo.v", "--tb", "fifo_tb.v", "--min-score", "90"]) == 0
    assert main(["fifo.v", "--tb", "fifo_tb.v", "--min-score", "99"]) == 1


def test_any_command_can_run_the_tests(fifo):
    command = "iverilog -g2012 -o s fifo.v fifo_tb.v && vvp -n s"
    assert main(["fifo.v", "--run", command, "--no-tests"]) == 0
    first = result()
    main(["fifo.v", "--tb", "fifo_tb.v", "--no-tests"])
    assert first["caught"] == result()["caught"] > 0


def test_combinational_design(project):
    project(
        max3="module max3(input [3:0] a, b, output [3:0] y);\nassign y = a > b ? a : b;\nendmodule\n",
        tb=weak_bench("max3", {"a": 4, "b": 4}, "#1 a = 3; #1"),
    )
    assert main(["max3.v", "--tb", "tb.v"]) == 0
    found = {m["new"]: m for m in result()["missed"]}
    assert found[">="]["harmless"]  # a and b are equal there
    assert found["b : a"]["test"]


def test_deep_bug_needs_several_cycles(project):
    project(
        count="module count(input clk, rst, output reg [3:0] n, output top);\nassign top = n == 9;\n"
        "always @(posedge clk) if (rst) n <= 0; else n <= n + 1;\nendmodule\n",
        tb=weak_bench("count", {"clk": 1, "rst": 1}, "rst = 1; #1 clk = 1; #1 clk = 0; #1"),
    )
    main(["count.v", "--tb", "tb.v"])
    (item,) = [m for m in result()["missed"] if m["old"] == "9"]
    assert "takes 1" in Path("mutant-rtl-out", item["test"]).read_text()


def test_inputs_wider_than_64_bits(project):
    project(
        wide="module wide(input clk, input [99:0] a, output reg [99:0] y);\n"
        "always @(posedge clk) y <= a + 100'd77;\nendmodule\n",
        tb=weak_bench("wide", {"clk": 1, "a": 100}, "#1"),
    )
    main(["wide.v", "--tb", "tb.v"])
    assert result()["score_with_tests"] == 100


def test_two_clocks_get_tests_from_random_inputs(project):
    project(
        two="module two(input c1, c2, d, output reg p, q);\n"
        "always @(posedge c1) p <= !d;\nalways @(posedge c2) q <= !d;\nendmodule\n",
        tb=weak_bench("two", {"c1": 1, "c2": 1, "d": 1}, "#1"),
    )
    assert main(["two.v", "--tb", "tb.v"]) == 0
    assert (result()["score"], result()["score_with_tests"]) == (0, 100)


def test_harmless_bugs_really_are_harmless(project):
    """Random simulation must never tell a bug that was proved harmless from the original."""
    text = """module mix(input clk, rst, input [3:0] a, b, output reg [3:0] y, output reg [1:0] s, output z);
    wire big = a > b;
    assign z = (y == 4'd3) || (big && !big);
    always @(posedge clk)
        if (rst) begin y <= 0; s <= 0; end
        else begin
            if (s == 2'd3) s <= 0; else s <= s + 1;
            if (big) y <= a - b; else if (a == b) y <= 0; else y <= b - a;
        end
endmodule
"""
    project(mix=text, tb=weak_bench("mix", {"clk": 1, "rst": 1, "a": 4, "b": 4}, "#1"))
    main(["mix.v", "--tb", "tb.v"])
    harmless = [m for m in result()["missed"] if m["harmless"]]
    assert len(harmless) >= 2
    generator = random.Random(1)  # noqa: S311
    drive = "rst = 1; #1 clk = 1; #1 clk = 0;"
    for _ in range(400):
        a, b, rst = generator.randrange(16), generator.randrange(16), generator.random() < 0.05
        drive += f'a={a};b={b};rst={int(rst)};#1 $display("%b %b %b", y, s, z); clk=1;#1 clk=0;\n'
    bench = weak_bench("mix", {"clk": 1, "rst": 1, "a": 4, "b": 4}, drive).replace(
        "mix dut(", "wire [3:0] y; wire [1:0] s; wire z; mix dut(.y(y), .s(s), .z(z), "
    )
    Path("random.v").write_text(bench)
    wanted = simulate("mix.v", "random.v")
    for item in harmless:
        lines = text.splitlines(keepends=True)
        line = lines[item["line"] - 1]
        spots = [line[:i] + item["new"] + line[i + len(item["old"]) :]
                 for i in range(len(line)) if line.startswith(item["old"], i)]  # fmt: skip
        outputs = []
        for changed in spots:
            Path("buggy.v").write_text("".join([*lines[: item["line"] - 1], changed, *lines[item["line"] :]]))
            built = subprocess.run(
                ["iverilog", "-g2012", "-o", "b", "buggy.v", "random.v"], capture_output=True
            )
            if built.returncode == 0:
                outputs.append(subprocess.run(["vvp", "-n", "b"], capture_output=True, text=True).stdout)
        assert wanted in outputs, item


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["none.v", "--tb", "tb.v"], "no such file"),
        (["ok.v", "--tb", "bad.v"], "does not compile"),
        (["ok.v", "--tb", "red.v"], "does not pass on the original"),
        (["ok.v", "--run", "exit 3"], "exit code 3"),
        (["empty.v", "--tb", "tb.v"], "no place to plant a bug"),
        (["/etc/hostname", "--tb", "tb.v"], "outside the current folder"),
    ],
)
def test_errors_are_explained(project, capsys, arguments, message):
    project(
        ok="module ok(input a, output y);\nassign y = !a;\nendmodule\n",
        empty="module empty(input a, output y);\nassign y = a;\nendmodule\n",
        tb="module tb; initial $finish; endmodule\n",
        bad="module tb; nonsense endmodule\n",
        red='module tb; initial begin $display("3 errors"); $finish; end endmodule\n',
    )
    assert main(arguments) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("line", "verdict"),
    [
        ("All tests passed, 0 errors", MISSED),
        ("Errors: 0", MISSED),
        ("no mismatches found", MISSED),
        ("Errors: 10", CAUGHT),
        ("2 tests failed", CAUGHT),
        ("MISMATCH at 40", CAUGHT),
        ("0 warnings, 1 error", CAUGHT),
    ],
)
def test_reading_the_output(tmp_path, line, verdict):
    from mutant_rtl.simulate import Result

    complaint = Bench(tmp_path)._complaint(Result(0, line, 0.1))
    assert (CAUGHT if complaint else MISSED) == verdict


def test_a_hanging_simulation_is_stopped_and_counts_as_caught(project):
    project(
        loop="module loop(input a, output y);\nassign y = !a;\nendmodule\n",
        tb="module tb; reg a = 0; wire y; loop dut(a, y);\n"
        "initial begin #1; while (y !== 1) #1; $finish; end\nendmodule\n",
    )
    main(["loop.v", "--tb", "tb.v", "--no-tests"])
    assert result()["caught"] == 1


def inspect(project, text, top):
    project(design=text)
    return Prover(Path.cwd(), ["design.v"], [], top)


@pytest.mark.parametrize(
    ("ports", "body", "problem"),
    [
        ("input c, d, inout p, output q", "assign p = c ? d : 1'bz;\nassign q = p;", "inout"),
        (
            "input c, d, output reg q, r",
            "always @(posedge c) q <= d;\nalways @(negedge c) r <= d;",
            "both edges",
        ),
        ("input c, d, output reg q", "always @(negedge c) q <= d;", "falling"),
        ("input c, d, output reg q", "wire k = !(c & d);\nalways @(posedge k) q <= d;", "made inside"),
        ("input c, d, output reg q", "always @(*) if (c) q = d;", "latches"),
        ("input c, d, output reg q", "always @(posedge c) q <= d;", ""),
    ],
)
def test_designs_that_yosys_cannot_follow_are_recognised(project, ports, body, problem):
    found = inspect(project, f"module m({ports});\n{body}\nendmodule\n", "m").design.problem
    assert problem in found and bool(problem) == bool(found)


def test_a_test_that_does_not_show_the_bug_is_thrown_away(project):
    prover = inspect(project, "module m(input a, b, output y);\nassign y = a & b;\nendmodule\n", "m")
    bug = next(b for b in find(Path("design.v"), [], []) if b.new == "|")
    assert _write_test(prover, bug, [{"a": "1", "b": "1"}], "same") == ""
    assert "FAIL" in _write_test(prover, bug, [{"a": "0", "b": "1"}], "differs")


def test_unknown_bits_are_not_a_difference():
    assert not _differs("x1", "01")
    assert _differs("x1", "00")
    assert _differs("1", "x")


def test_a_bug_that_does_not_compile_is_left_out(project):
    project(m="module m(input a, output y);\nassign y = a;\nendmodule\n", tb=weak_bench("m", {"a": 1}, "#1"))
    broken = Bug("m.v", 2, 40, 41, "a", "missing_module(", "nonsense", "assign y = a;", 11)
    report = hunt(Bench(Path.cwd(), build=["m.v", "tb.v"]), None, [broken], 1, print)
    assert (report.caught, report.invalid, report.missed, report.score()) == (0, 1, [], 100)
