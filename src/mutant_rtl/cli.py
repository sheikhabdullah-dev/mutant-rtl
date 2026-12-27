"""Command line."""

import argparse
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from mutant_rtl import MutantError, __version__
from mutant_rtl.bugs import find
from mutant_rtl.hunt import Report, choose, hunt
from mutant_rtl.prove import Prover
from mutant_rtl.simulate import FAIL_WORDS, Bench

GOOD, TOO_LOW, FAILED = 0, 1, 2


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="mutant-rtl",
        description="Plant small bugs in a Verilog design, show which ones the testbench misses, "
        "and write tests that catch them.",
    )
    top.add_argument("design", nargs="+", help="design files to plant bugs in")
    how = top.add_mutually_exclusive_group(required=True)
    how.add_argument("--tb", action="append", metavar="FILE", help="testbench file, run with Icarus Verilog")
    how.add_argument(
        "--run", metavar="COMMAND", help="any shell command that runs the tests, such as 'make test'"
    )
    top.add_argument(
        "--lib", action="append", default=[], metavar="FILE", help="design file to leave as it is"
    )
    top.add_argument("--top", help="top module of the design (default: found by Yosys)")
    top.add_argument("-I", dest="includes", action="append", default=[], metavar="DIR", help="include folder")
    top.add_argument("-D", dest="defines", action="append", default=[], metavar="NAME[=VALUE]", help="macro")
    top.add_argument("--pass", dest="passes", metavar="REGEX", help="the output must contain this to pass")
    top.add_argument(
        "--fail",
        dest="fails",
        metavar="REGEX",
        default=FAIL_WORDS,
        help="output that means a failure (default: words such as error, fail and mismatch)",
    )
    top.add_argument("--max", type=_positive, metavar="N", help="try only N bugs, picked at random")
    top.add_argument("--seed", type=int, default=0, help="seed for --max")
    top.add_argument(
        "--depth", type=_positive, default=20, metavar="N", help="longest test to look for, in cycles"
    )
    top.add_argument(
        "--limit", type=_positive, default=30, metavar="SEC", help="time for one question to Yosys"
    )
    top.add_argument("--no-tests", action="store_true", help="only list the missed bugs; needs no Yosys")
    top.add_argument(
        "--out", type=Path, default=Path("mutant-rtl-out"), help="folder for tests and report.json"
    )
    top.add_argument("--min-score", type=float, metavar="PERCENT", help="exit with 1 below this score")
    top.add_argument("--jobs", type=_positive, default=os.cpu_count() or 1, help="parallel runs")
    top.add_argument("--verbose", action="store_true", help="log every bug")
    top.add_argument("--version", action="version", version=f"mutant-rtl {__version__}")
    return top


def _positive(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive number")
    return int(text)


def main(arguments: list[str] | None = None) -> int:
    options = parser().parse_args(arguments)
    level = logging.INFO if options.verbose else logging.WARNING
    logging.basicConfig(level=level, stream=sys.stderr, format="mutant-rtl: %(message)s")
    try:
        return work(options)
    except MutantError as error:
        print(f"mutant-rtl: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        print("mutant-rtl: stopped", file=sys.stderr)
    return FAILED


def work(options) -> int:
    needed = ["iverilog", "vvp"] if options.tb or not options.no_tests else []
    needed += [] if options.no_tests else ["yosys"]
    for tool in needed:
        if not shutil.which(tool):
            hint = "" if tool != "yosys" else ", or use --no-tests"
            raise MutantError(f"{tool} is not installed{hint}")
    folder = Path.cwd()
    design = [_inside(folder, name) for name in options.design]
    lib = [_inside(folder, name) for name in options.lib]
    flags = [f"-I{Path(i).resolve()}" for i in options.includes] + [f"-D{d}" for d in options.defines]
    bugs = [bug for name in design for bug in find(Path(name), options.includes, options.defines)]
    if not bugs:
        raise MutantError("no place to plant a bug in these files")
    bugs = choose(bugs, options.max, options.seed)
    build = [*flags, *design, *lib, *(_inside(folder, name) for name in options.tb or [])]
    test = Bench(folder, options.run, build, options.passes, options.fails)
    prover = None
    if not options.no_tests:
        prover = Prover(folder, [*design, *lib], flags, options.top, options.depth, options.limit)
    report = hunt(test, prover, bugs, options.jobs, lambda text: print(text, file=sys.stderr))
    save(report, options.out)
    print(render(report, options.out))
    if options.min_score is not None and report.score() < options.min_score:
        return TOO_LOW
    return GOOD


def _inside(folder: Path, name: str) -> str:
    """The path relative to the project, which is the current folder."""
    path = Path(name).resolve()
    if not path.is_file():
        raise MutantError(f"no such file: {name}")
    if not path.is_relative_to(folder.resolve()):
        raise MutantError(f"{name} is outside the current folder; run mutant-rtl from the project folder")
    return str(path.relative_to(folder.resolve()))


def save(report: Report, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("missed_*.v"):  # tests of an earlier run
        old.unlink()
    for name, text in report.tests.items():
        (out / name).write_text(text)
    missed = [
        {
            "file": m.bug.file, "line": m.bug.line, "what": m.bug.what, "old": m.bug.old, "new": m.bug.new,
            "harmless": m.harmless, "test": m.test, "note": m.note,
        }
        for m in report.missed
    ]  # fmt: skip
    body = {
        "score": round(report.score(), 1), "score_with_tests": round(report.score(True), 1),
        "planted": report.planted, "caught": report.caught, "harmless": report.harmless,
        "invalid": report.invalid, "missed": missed,
    }  # fmt: skip
    (out / "report.json").write_text(json.dumps(body, indent=2) + "\n")


def render(report: Report, out: Path) -> str:
    real = report.real
    lines = [
        f"{report.planted} bugs planted, {report.caught} caught, {len(real)} missed, "
        f"{report.harmless} harmless ({report.seconds:.0f} s)",
    ]
    if report.invalid:
        lines.append(f"{report.invalid} did not compile and do not count")
    for number, item in enumerate(real, 1):
        bug = item.bug
        lines += ["", f"MISSED {number}  {bug.file}:{bug.line}  {bug.what}"]
        lines += [f"    - {bug.source.strip()}", f"    + {bug.changed_line().strip()}"]
        if item.test:
            lines.append(f"    caught by {out / item.test}")
        elif item.note and not report.design_note:
            lines.append(f"    no test: {item.note}")
    if report.design_note and real:
        lines += ["", f"No tests could be written: {report.design_note}."]
    lines += ["", f"Score: {report.score():.0f}% of the bugs that matter were caught."]
    if report.tests:
        noun = "test" if len(report.tests) == 1 else "tests"
        lines.append(f"With the {len(report.tests)} new {noun} in {out}: {report.score(True):.0f}%.")
    return "\n".join(lines)
