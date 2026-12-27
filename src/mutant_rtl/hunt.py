"""The whole job: plant bugs, run the testbench, explain what was missed."""

import logging
import random
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from mutant_rtl import bugs as planting
from mutant_rtl.bugs import Bug
from mutant_rtl.prove import DIFFERS, HARMLESS, Finding, Prover
from mutant_rtl.simulate import CAUGHT, INVALID, MISSED, Bench, execute
from mutant_rtl.testgen import random_steps, recorded, testbench

log = logging.getLogger(__name__)


@dataclass
class Missed:
    bug: Bug
    harmless: bool = False
    test: str = ""  # file name of a test that catches it
    note: str = ""  # why there is no answer


@dataclass
class Report:
    planted: int
    caught: int
    invalid: int
    missed: list[Missed]
    tests: dict[str, str] = field(default_factory=dict)  # file name -> Verilog
    seconds: float = 0
    design_note: str = ""

    @property
    def harmless(self) -> int:
        return sum(m.harmless for m in self.missed)

    @property
    def real(self) -> list[Missed]:
        return [m for m in self.missed if not m.harmless]

    def score(self, with_tests: bool = False) -> float:
        """Share of the bugs that matter which the tests catch, in percent."""
        total = self.caught + len(self.real)
        caught = self.caught + (sum(bool(m.test) for m in self.real) if with_tests else 0)
        return 100 * caught / total if total else 100.0


def hunt(
    test: Bench, prover: Prover | None, bugs: list[Bug], jobs: int, progress: Callable[[str], None]
) -> Report:
    start = time.monotonic()
    baseline = test.check()
    progress(f"testbench passes on the original in {baseline:.1f} s; trying {len(bugs)} bugs")
    with ThreadPoolExecutor(jobs) as pool:
        verdicts = list(pool.map(test.try_bug, bugs))
    missed = [Missed(bug) for bug, verdict in zip(bugs, verdicts, strict=True) if verdict == MISSED]
    report = Report(len(bugs), verdicts.count(CAUGHT), verdicts.count(INVALID), missed)
    if prover and missed:
        progress(f"{len(missed)} bugs were not noticed; working out what they do")
        _explain(prover, report, jobs)
    report.seconds = time.monotonic() - start
    return report


def _explain(prover: Prover, report: Report, jobs: int) -> None:
    """Prove each missed bug harmless or find a test for it. A test may cover several bugs."""
    waiting = list(report.missed)
    if not prover.design.outputs:
        report.design_note = prover.design.problem
        return
    guesses = _Guesses(prover)
    with ThreadPoolExecutor(jobs) as pool:
        while waiting:
            batch, waiting = waiting[:jobs], waiting[jobs:]
            for item, finding in zip(batch, list(pool.map(partial(_ask, prover), batch)), strict=True):
                item.harmless, item.note = finding.kind == HARMLESS, finding.note
                if item.harmless or item.test:
                    continue
                name = f"missed_{len(report.tests) + 1:02d}"
                text = ""
                if finding.kind == DIFFERS:
                    text = _write_test(prover, item.bug, finding.inputs, name)
                    item.note = "Yosys sees a difference that does not show in simulation"
                if not text:
                    text = _write_test(prover, item.bug, guesses.find(item.bug), name)
                if not text:
                    item.note += ", and random inputs show none"
                    continue
                report.tests[f"{name}.v"] = text
                item.test, item.note = f"{name}.v", ""
                others = [m for m in [*batch, *waiting] if not m.test and not m.harmless]
                hits = list(pool.map(lambda m, t=text: _catches(prover, t, m.bug), others))
                for other, hit in zip(others, hits, strict=True):
                    if hit:
                        other.test, other.note = f"{name}.v", ""
                waiting = [m for m in waiting if not m.test]


def _ask(prover: Prover, item: Missed) -> Finding:
    return prover.ask(item.bug, planting.read(prover.folder / item.bug.file))


class _Guesses:
    """Long random runs of the original design, kept to compare every hard bug with."""

    def __init__(self, prover: Prover):
        self.prover = prover
        self.stretches = random_steps(prover.design)
        self.benches = [testbench(prover.design, steps, "recorder", []) for steps in self.stretches]
        self.outputs: dict[int, list[dict]] = {}

    def find(self, bug: Bug) -> list[dict]:
        """Inputs up to the first step where the bug shows, or nothing."""
        for number, bench in enumerate(self.benches):
            if number not in self.outputs:
                self.outputs[number] = recorded(_simulate(self.prover, bench, None))
            changed = recorded(_simulate(self.prover, bench, bug))
            for step, (wanted, got) in enumerate(zip(self.outputs[number], changed, strict=False)):
                if any(_differs(wanted[port], got.get(port, "")) for port in wanted):
                    return self.stretches[number][: step + 1]
        return []


def _differs(wanted: str, got: str) -> bool:
    return any(w != "x" and w != g for w, g in zip(wanted, got, strict=False))


def _write_test(prover: Prover, bug: Bug, inputs: list[dict], name: str) -> str:
    """The finished testbench, or nothing unless it passes on the original and fails on the bug."""
    if not inputs:
        return ""
    design = prover.design
    recording = _simulate(prover, testbench(design, inputs, "recorder", []), None)
    expected = recorded(recording)
    if len(expected) != len(inputs):
        log.info("no recording for %s: %s", name, recording[-300:])
        return ""
    notes = [
        f"{bug.file}, line {bug.line}: the testbench did not notice when {bug.what}.",
        f"This test does. It takes {len(inputs)} {'clock cycles' if design.clocks else 'steps'}.",
        "Expected values were recorded from the design as it is: check that they are what you want.",
    ]
    text = testbench(design, inputs, name, notes, expected)
    return text if _passes(_simulate(prover, text, None)) and _catches(prover, text, bug) else ""


def _catches(prover: Prover, text: str, bug: Bug) -> bool:
    return "FAIL:" in _simulate(prover, text, bug)


def _passes(output: str) -> bool:
    return "PASS" in output.split()


def _simulate(prover: Prover, text: str, bug: Bug | None) -> str:
    """Output of one of our testbenches with the design, or with the design and a bug."""
    with tempfile.TemporaryDirectory(prefix="mutant-rtl-") as temporary:
        folder = Path(temporary)
        (folder / "test.v").write_text(text)
        files = [str(prover.folder / name) for name in prover.files]
        if bug:
            changed = folder / Path(bug.file).name
            changed.write_bytes(bug.apply(planting.read(prover.folder / bug.file)))
            files[prover.files.index(bug.file)] = str(changed)
        build = ["iverilog", "-g2012", "-o", "test.sim", *prover.read, *files, "test.v"]
        built = execute(build, folder, 60)
        if built.code != 0:
            return built.output
        return execute(["vvp", "-n", "test.sim"], folder, 30).output


def choose(bugs: list[Bug], most: int | None, seed: int) -> list[Bug]:
    """At most `most` bugs, picked evenly at random but always the same for one seed."""
    if most is None or len(bugs) <= most:
        return bugs
    chosen = set(random.Random(seed).sample(range(len(bugs)), most))  # noqa: S311
    return [bug for number, bug in enumerate(bugs) if number in chosen]
