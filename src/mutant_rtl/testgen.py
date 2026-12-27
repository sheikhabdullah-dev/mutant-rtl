"""Turn an input sequence into a small self-checking Verilog testbench."""

import random
import re

from mutant_rtl.prove import Design

RECORD = "RECORD"


def testbench(design: Design, steps: list[dict], name: str, notes: list[str], expected=None) -> str:
    """A testbench that plays the steps. Without `expected` it only prints the outputs."""
    clocks = design.clocks
    inputs = [p for p in design.inputs if p.name not in clocks]
    widest = max(p.width for p in design.outputs)
    lines = [f"// {note}" for note in notes]
    lines += ["`timescale 1ns / 1ps", f"module {name};"]
    lines += [f"    reg {clock} = 0;" for clock in clocks]
    lines += [f"    reg {_range(p)}{p.name};" for p in inputs]
    lines += [f"    wire {_range(p)}{p.name};" for p in design.outputs]
    lines += ["    integer errors = 0;", ""]
    ports = ", ".join(f".{p.name}({p.name})" for p in [*design.inputs, *design.outputs])
    lines += [f"    {design.top} dut ({ports});", ""]
    if expected:
        lines += _checker(widest)
    lines += ["    initial begin"]
    known: dict[str, str] = {}
    for number, step in enumerate(steps):
        changes = [p for p in inputs if known.get(p.name) != step.get(p.name, "0" * p.width)]
        known |= {p.name: step.get(p.name, "0" * p.width) for p in changes}
        lines.append(f"        // cycle {number + 1}" if clocks else f"        // step {number + 1}")
        lines += [f"        {p.name} = {_literal(p.width, known[p.name])};" for p in changes]
        lines.append("        #4;")
        for port in design.outputs:
            if expected is None:
                lines.append(f'        $display("{RECORD} {number} {port.name} %b", {port.name});')
            elif set(expected[number][port.name]) & {"0", "1"}:
                wanted = _literal(port.width, expected[number][port.name])
                lines.append(f'        check("{port.name}", {number + 1}, {port.name}, {wanted});')
        if clocks:
            up, down = (" ".join(f"{clock} = {level};" for clock in clocks) for level in (1, 0))
            lines.append(f"        #1 {up} #5 {down}")
        else:
            lines.append("        #1;")
    if expected:
        lines += [
            '        if (errors == 0) $display("PASS");',
            '        else $display("FAIL: %0d wrong outputs", errors);',
        ]
    lines += ["        $finish;", "    end", "endmodule", ""]
    return "\n".join(lines)


def random_steps(design: Design, seed: int = 1) -> list[list[dict]]:
    """Stretches of random inputs for the questions Yosys cannot answer.

    Each one-bit input leans to 0 or 1 for a whole stretch and starts at its rare value, so a reset
    of either polarity is likely to be pressed first and then released."""
    chance = random.Random(seed)  # noqa: S311
    stretches = []
    for length in [40] * 10 + [300] * 4:
        lean = {p.name: chance.choice((0.02, 0.5, 0.98)) for p in design.inputs if p.width == 1}
        steps = []
        for number in range(length):
            step = {}
            for port in design.inputs:
                if port.name in design.clocks:
                    continue
                if port.width == 1:
                    usual = chance.random() < lean[port.name]
                    step[port.name] = str(int(lean[port.name] < 0.5 if number < 2 else usual))
                else:
                    step[port.name] = f"{chance.getrandbits(port.width):0{port.width}b}"
            steps.append(step)
        stretches.append(steps)
    return stretches


def recorded(output: str) -> list[dict]:
    """Outputs of each step, from the output of a recording testbench."""
    steps: list[dict] = []
    for number, port, bits in re.findall(rf"^{RECORD} (\d+) (\w+) ([01xzXZ]+)$", output, re.M):
        while len(steps) <= int(number):
            steps.append({})
        steps[int(number)][port] = re.sub("[xzXZ]", "x", bits)
    return steps


def _checker(width: int) -> list[str]:
    text = f"""\
    // Compares every bit whose value is known. An x in `wanted` means: not checked.
    task check(input [8*32-1:0] name, input integer cycle, input [{width - 1}:0] got, wanted);
        integer i;
        reg same;
        begin
            same = 1;
            for (i = 0; i < {width}; i = i + 1)
                if (wanted[i] !== 1'bx && got[i] !== wanted[i]) same = 0;
            if (!same) begin
                errors = errors + 1;
                $display("cycle %0d: %0s is %b, expected %b", cycle, name, got, wanted);
            end
        end
    endtask
"""
    return text.split("\n")


def _range(port) -> str:
    return f"[{port.width - 1}:0] " if port.width > 1 else ""


def _literal(width: int, bits: str) -> str:
    """Hexadecimal for wide known values, binary for the rest."""
    if width > 8 and not set(bits) & {"x"}:
        return f"{width}'h{int(bits, 2):x}"
    return f"{width}'b{bits}"
