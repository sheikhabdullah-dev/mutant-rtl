"""Ask Yosys what a missed bug does: nothing at all, or something, and with which inputs."""

import json
import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from mutant_rtl.simulate import execute

log = logging.getLogger(__name__)
HARMLESS, DIFFERS, UNKNOWN = "harmless", "differs", "unknown"
# Names of plain wires are hidden in the end, so that only registers and ports are compared.
PREPARE = (
    "proc; flatten; memory_map; opt_expr; opt_clean; "
    "select -set registers t:$*dff* %co1:+[Q] w:* %i; "
    "async2sync; opt_expr; wreduce; opt; opt_clean; "
    "rename -hide w:* @registers %d i:* %d o:* %d; opt_clean"
)
FLIP_FLOPS = re.compile(r"\$_?(s|a|al|sd)?dff")
LATCHES = re.compile(r"\$_?(ad|d|ds|s)?(latch|r_)|\$sr$|\$_SR_")


@dataclass
class Port:
    name: str
    width: int


@dataclass
class Design:
    top: str
    inputs: list[Port]
    outputs: list[Port]
    clocks: list[str]
    problem: str = ""  # why Yosys cannot answer questions about it


@dataclass
class Finding:
    kind: str
    inputs: list[dict] = field(default_factory=list)  # one {port: bits} for each clock cycle
    note: str = ""


@dataclass
class Prover:
    """Reads the design files once for each question; `read` holds the Yosys arguments for them."""

    folder: Path
    files: list[str]
    read: list[str]
    top: str | None
    depth: int = 20
    limit: float = 30

    def __post_init__(self):
        self.design = self._inspect()

    def _load(self, folder: Path) -> str:
        names = " ".join(_quoted(folder / name) for name in self.files)
        top = f"-top {self.top}" if self.top else "-auto-top"
        return f"read_verilog -sv {' '.join(self.read)} {names}; hierarchy -check {top}"

    def _inspect(self) -> Design:
        with tempfile.TemporaryDirectory(prefix="mutant-rtl-") as temporary:
            target = Path(temporary, "design.json")
            script = f"{self._load(self.folder)}; proc; flatten; memory_map; opt_clean; write_json {target}"
            result = execute(["yosys", "-q", "-p", script], Path(temporary), 4 * self.limit)
            if result.code != 0:
                return Design(self.top or "", [], [], [], f"Yosys cannot read the design: {_error(result)}")
            modules = json.loads(target.read_text())["modules"]
        name, module = next((n, m) for n, m in modules.items() if int(m["attributes"].get("top", "0"), 2))
        self.top = name.lstrip("\\")
        ports = {"input": [], "output": [], "inout": []}
        for port, body in module["ports"].items():
            ports[body["direction"]].append(Port(port, len(body["bits"])))
        clocks, problem = _clocks(module)
        if ports["inout"]:
            problem = "it has inout ports"
        elif not ports["output"]:
            problem = "it has no outputs"
        elif not all(re.fullmatch(r"[A-Za-z_]\w*", p.name) for group in ports.values() for p in group):
            problem = "a port has an unusual name"
        return Design(self.top, ports["input"], ports["output"], clocks, problem)

    def ask(self, bug, data: bytes) -> Finding:
        """Compare the design with and without the bug. `data` is the original file."""
        if self.design.problem:
            return Finding(UNKNOWN, note=self.design.problem)
        with tempfile.TemporaryDirectory(prefix="mutant-rtl-") as temporary:
            folder = Path(temporary)
            for name in self.files:
                target = folder / "buggy" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((self.folder / name).read_bytes())
            (folder / "buggy" / bug.file).write_bytes(bug.apply(data))
            both = [
                self._load(self.folder), PREPARE, "rename -top gold", "design -stash gold", "design -reset",
                self._load(folder / "buggy"), PREPARE, "rename -top gate",
                "design -copy-from gold -as gold gold",
            ]  # fmt: skip
            equal = [
                *both, "equiv_make gold gate equiv", "hierarchy -top equiv", "equiv_simple", "equiv_induct",
                "equiv_status -assert",
            ]  # fmt: skip
            result = execute(["yosys", "-q", "-p", "; ".join(equal)], folder, self.limit)
            if result.code == 0:
                return Finding(HARMLESS)
            return self._search(both, folder)

    def _search(self, both: list[str], folder: Path) -> Finding:
        """Look for the shortest input sequence, from power-up, that makes an output differ."""
        steps = f"-tempinduct-baseonly -maxsteps {self.depth}" if self.design.clocks else ""
        script = [
            *both,
            "miter -equiv -ignore_gold_x -flatten gold gate miter",
            "hierarchy -top miter",
            "opt_clean",
            f"sat -set-init-undef -set-def-inputs {steps} -prove trigger 0 -show-inputs"
            " -dump_json wave.json miter",
        ]
        result = execute(["yosys", "-p", "; ".join(script)], folder, self.limit)
        wave = folder / "wave.json"
        if wave.exists():
            inputs = _wave(wave.read_text(), {p.name: p.width for p in self.design.inputs})
            # With a clock the first column is the state at power-up; without one it is the answer.
            inputs = inputs[1:] if self.design.clocks else inputs[:1]
            if inputs:
                return Finding(DIFFERS, inputs)
        if result.code is None:
            done = re.findall(r"\[base case (\d+)\]", result.output)
            reached = int(done[-1]) - 1 if done else 0
            return Finding(UNKNOWN, note=f"no difference in the first {reached} cycles, then time ran out")
        if result.code != 0:
            return Finding(UNKNOWN, note=f"Yosys stopped: {_error(result)}")
        if self.design.clocks:
            return Finding(UNKNOWN, note=f"no difference in the first {self.depth} cycles")
        return Finding(HARMLESS)


def _clocks(module: dict) -> tuple[list[str], str]:
    """The clock inputs of a design, and the reason why Yosys cannot follow it cycle by cycle, if any."""
    inputs = {
        body["bits"][0]: name
        for name, body in module["ports"].items()
        if body["direction"] == "input" and len(body["bits"]) == 1
    }
    edges, problem = set(), ""
    for cell in module["cells"].values():
        kind = cell["type"]
        if LATCHES.match(kind):
            problem = "it has latches"
        elif FLIP_FLOPS.match(kind):
            edges.add((cell["connections"]["CLK"][0], int(cell["parameters"]["CLK_POLARITY"], 2)))
        elif not kind.startswith("$"):
            problem = f"module {kind} is missing"
    clocks = sorted({inputs[bit] for bit, _ in edges if bit in inputs})
    if len(edges) > 1:
        problem = "it uses more than one clock, or both edges"
    elif edges and not clocks:
        problem = "its clock is made inside the design"
    elif edges and not next(iter(edges))[1]:
        problem = "it works on the falling clock edge"
    return clocks, problem


def _wave(text: str, widths: dict[str, int]) -> list[dict]:
    """Read the input values of each step from the wave file that Yosys writes."""
    steps: list[dict] = []
    row = re.compile(r'"name": "in_(\w+)", "wave": "([^"]*)"(?:, "data": \[([^\]]*)\])?')
    for name, wave, data in row.findall(text):
        if name not in widths:
            continue
        values = [item.strip().strip('"') for item in data.split(",")] if data else []
        current, index = "0", 0
        for step, symbol in enumerate(wave):
            if symbol != ".":  # a dot repeats the value before it
                current = values[index] if values else symbol
                index += 1
            while len(steps) <= step:
                steps.append({})
            steps[step][name] = re.sub("[^01]", "0", current).zfill(widths[name])[-widths[name] :]
    return steps


def _quoted(path: Path) -> str:
    return '"' + str(path).replace('"', '\\"') + '"'


def _error(result) -> str:
    if result.code is None:
        return "it took too long"
    found = [line for line in result.output.splitlines() if "ERROR" in line]
    return (found or result.output.strip().splitlines() or ["no message"])[-1].strip()
