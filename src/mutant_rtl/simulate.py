"""Run a testbench on a copy of the project and decide whether it noticed anything."""

import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from mutant_rtl import MutantError

log = logging.getLogger(__name__)
CAUGHT, MISSED, INVALID = "caught", "missed", "invalid"
FAIL_WORDS = r"(?i)\b(errors?|fail(ed|ures?|s)?|mismatch(es|ed)?|fatal|incorrect|wrong)\b"
# "0 errors", "no mismatches" and "failures: 0" are good news.
GOOD_NEWS = re.compile(
    r"(?i)\b(0|no|zero)\s+(\w+\s+)?(errors?|fail\w*|mismatch\w*)\b|\b(errors?|fail\w*|mismatch\w*)\s*[:=]\s*0+\b"
)
SKIP = shutil.ignore_patterns(".git", "__pycache__", "node_modules", ".venv", "obj_dir", "*.vcd", "*.fst")
MAX_PROJECT = 200 * 1024 * 1024


@dataclass
class Result:
    code: int | None  # None after a timeout
    output: str
    seconds: float


def execute(command: list[str] | str, folder: Path, limit: float, text: str | None = None) -> Result:
    """Run a command, and stop it with everything it started when it takes too long."""
    start = time.monotonic()
    process = subprocess.Popen(
        command, cwd=folder, shell=isinstance(command, str), text=True, errors="replace",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    )  # fmt: skip
    try:
        output, _ = process.communicate(text, timeout=limit)
        return Result(process.returncode, output, time.monotonic() - start)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return Result(None, output, time.monotonic() - start)


@dataclass
class Bench:
    """How to run the user's test: files for Icarus Verilog, or any shell command."""

    folder: Path  # the project
    command: str | None = None
    build: list[str] = field(default_factory=list)  # Icarus arguments
    passes: str | None = None
    fails: str = FAIL_WORDS
    limit: float = 60

    def check(self) -> float:
        """The test must pass on the original design. Returns how long it took."""
        size = sum(f.stat().st_size for f in _files(self.folder))
        if self.command and size > MAX_PROJECT:
            raise MutantError(f"{self.folder} holds {size >> 20} MiB; run this in the project folder only")
        with self.copy() as folder:
            result, compiled = self._run(folder)
        tail = "\n".join(result.output.strip().splitlines()[-15:])
        if not compiled:
            raise MutantError(f"the original design does not compile:\n{tail}")
        reason = self._complaint(result)
        if reason:
            raise MutantError(
                f"the testbench does not pass on the original design ({reason}). Output:\n{tail}\n"
                "If this output means success, describe it with --pass or --fail."
            )
        self.limit = max(10.0, 10 * result.seconds)
        return result.seconds

    def try_bug(self, bug) -> str:
        with self.copy() as folder:
            target = folder / bug.file
            target.write_bytes(bug.apply(target.read_bytes()))
            result, compiled = self._run(folder)
        if not compiled:
            return INVALID
        reason = self._complaint(result)
        log.info("%s:%d %s: %s", bug.file, bug.line, bug.what, reason or "missed")
        return CAUGHT if reason else MISSED

    def _run(self, folder: Path) -> tuple[Result, bool]:
        if self.command:
            return execute(self.command, folder, self.limit), True
        built = execute(["iverilog", "-g2012", "-o", "mutant_rtl.sim", *self.build], folder, 120)
        if built.code != 0:
            return built, False
        return execute(["vvp", "-n", "mutant_rtl.sim"], folder, self.limit), True

    def _complaint(self, result: Result) -> str:
        """Why a run counts as failed, or an empty string."""
        if result.code is None:
            return "it did not finish"
        if result.code != 0:
            return f"exit code {result.code}"
        if self.passes:
            return "" if re.search(self.passes, result.output) else "the --pass text is absent"
        found = re.search(self.fails, GOOD_NEWS.sub("", result.output))
        return f"it printed {found.group(0)!r}" if found else ""

    @contextmanager
    def copy(self):
        with tempfile.TemporaryDirectory(prefix="mutant-rtl-") as temporary:
            folder = Path(temporary, "project")
            try:
                shutil.copytree(self.folder, folder, ignore=SKIP, symlinks=True)
            except OSError as error:
                raise MutantError(f"cannot copy {self.folder}: {error}") from error
            yield folder


def _files(folder: Path):
    return (f for f in folder.rglob("*") if f.is_file() and ".git" not in f.parts)
