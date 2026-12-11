"""The compiler shim raises a real compile's OOM score and changes nothing else.

A cache-miss compile is the sccache server's child, so it inherits the server's
score (ADR 016). The shim is the one process that runs inside that compile, so
these tests run the generated script against the real ``/proc`` and a fake
compiler that reports the score it started with.
"""

import dataclasses as dc
import os
import subprocess
from pathlib import Path

import pytest

from buildlimits import compiler_shim
from buildlimits.compiler_shim import (
    MARKER_VARIABLE,
    OOM_REPORT_VARIABLE,
    OOM_VARIABLE,
)

COMPILE = ["--crate-name", "x", "--out-dir", "out", "-C", "opt-level=0"]
PROBE = ["--print", "file-names", "--crate-name", "x"]
UNWRITABLE = "5000"  # the kernel refuses a score above 1000 with EINVAL.

# The fake compiler prints the score it runs at and the shim's variables it can
# still see, then exits with a chosen status after writing to both streams.
_FAKE = """#!/bin/sh
printf 'score=%s\\n' "$(cat /proc/self/oom_score_adj)"
env | grep -c '^BUILD_LIMITS_' | sed 's/^/leaked=/'
printf 'compiler-stderr' >&2
exit "${FAKE_STATUS:-0}"
"""


@dc.dataclass(frozen=True, slots=True)
class _Run:
    """What one shim call returned and the files it may have written."""

    result: subprocess.CompletedProcess[str]
    report: Path

    @property
    def score(self) -> int:
        """The score the compiler ran at."""
        line = next(
            line
            for line in self.result.stdout.splitlines()
            if line.startswith("score=")
        )
        return int(line.removeprefix("score="))


def _run(
    tmp_path: Path, arguments: list[str], extra: dict[str, str], *, status: int = 0
) -> _Run:
    """Install a shim over the fake compiler and run it once."""
    compiler = tmp_path / "toolchain" / "rustc"
    compiler.parent.mkdir(exist_ok=True)
    compiler.write_text(_FAKE, encoding="utf-8")
    compiler.chmod(0o755)
    shim = compiler_shim.install_shim(tmp_path / "shims", str(compiler))
    report = tmp_path / "report"
    environment = {
        "PATH": os.environ["PATH"],
        "FAKE_STATUS": str(status),
        OOM_REPORT_VARIABLE: str(report),
        **extra,
    }
    result = subprocess.run(
        [str(shim), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return _Run(result, report)


def test_a_compile_is_raised_to_the_requested_score(
    tmp_path: Path, base_score: int
) -> None:
    """The real compile runs at the score the supervisor asked for."""
    target = base_score + 5
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: str(target)})
    assert run.score == target, run.result.stdout
    assert not run.report.exists(), "a successful raise reports nothing"


def test_a_probe_is_not_ranked(tmp_path: Path, base_score: int) -> None:
    """A hashing probe runs no compile, so it keeps the score it inherited."""
    run = _run(tmp_path, PROBE, {OOM_VARIABLE: str(base_score + 5)})
    assert run.score == base_score, run.result.stdout


def test_a_higher_score_is_never_lowered(tmp_path: Path, base_score: int) -> None:
    """A score at or above the request is left alone, because lowering needs privilege."""
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: str(base_score)})
    assert run.score == base_score, run.result.stdout
    assert not run.report.exists(), "an already-ranked compile is not a failure"


def test_no_score_leaves_the_compile_unranked(tmp_path: Path, base_score: int) -> None:
    """Without the variable the shim behaves as it did before ranking."""
    run = _run(tmp_path, COMPILE, {})
    assert run.score == base_score, run.result.stdout


def test_a_refused_write_is_reported_without_changing_the_compile(
    tmp_path: Path, base_score: int
) -> None:
    """A write the kernel refuses is visible in the report, never in the compile."""
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: UNWRITABLE}, status=3)
    assert run.report.read_text(encoding="utf-8") == "unrankable\n", (
        "the supervisor can see the refusal"
    )
    assert run.result.returncode == 3, "the compiler's own status is preserved"
    assert run.result.stderr == "compiler-stderr", (
        "the streams carry only the compiler's"
    )
    assert run.score == base_score, "the compile still ran, unranked"


def test_the_shim_variables_never_reach_the_compiler(
    tmp_path: Path, base_score: int
) -> None:
    """The variables are consumed, so nothing downstream can see or hash them."""
    run = _run(
        tmp_path,
        COMPILE,
        {OOM_VARIABLE: str(base_score + 5), MARKER_VARIABLE: str(tmp_path / "marker")},
    )
    assert "leaked=0" in run.result.stdout, run.result.stdout


@pytest.mark.parametrize("junk", ["", "abc", "-5", "8 00", "1e3"])
def test_a_malformed_score_is_ignored(
    tmp_path: Path, base_score: int, junk: str
) -> None:
    """A value that is not a plain non-negative integer never reaches the kernel."""
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: junk})
    assert run.score == base_score, run.result.stdout
    assert not run.report.exists(), "a value the shim discards is not a refusal"
