"""The compiler shim raises a real compile's OOM score and changes nothing else.

A cache-miss compile is the sccache server's child, so it inherits the server's
score (ADR 016). The shim is the one process that runs inside that compile, so
these tests run the generated script against the real ``/proc`` and a fake
compiler that reports the score it started with.
"""

import dataclasses as dc
import os
import shlex
import string
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from buildlimits import compiler_shim
from buildlimits.compiler_shim import (
    MARKER_VARIABLE,
    OOM_REPORT_VARIABLE,
    OOM_VARIABLE,
)

COMPILE = ["--crate-name", "x", "--out-dir", "out", "-C", "opt-level=0"]
PROBE = ["--print", "file-names", "--crate-name", "x"]
OUT_OF_RANGE = "5000"  # reject before comparing or writing the process score.
_PROPERTY_SETTINGS = settings(max_examples=24, deadline=None, derandomize=True)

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
    tmp_path: Path,
    arguments: list[str],
    extra: dict[str, str],
    *,
    status: int = 0,
) -> _Run:
    """Install a shim over the fake compiler and run it once."""
    compiler = tmp_path / "toolchain" / "rustc"
    compiler.parent.mkdir(exist_ok=True)
    compiler.write_text(_FAKE, encoding="utf-8")
    compiler.chmod(0o755)
    shim = compiler_shim.install_shim(tmp_path / "shims", str(compiler))
    report = tmp_path / "report"
    extra = dict(extra)
    inherited_score = extra.pop("_TEST_INHERITED_SCORE", None)
    environment = {
        "PATH": os.environ["PATH"],
        "FAKE_STATUS": str(status),
        OOM_REPORT_VARIABLE: str(report),
        **extra,
    }
    command = [str(shim), *arguments]
    if inherited_score is not None:
        command = [
            "/bin/sh",
            "-c",
            'score=$1; shift; printf "%s\\n" "$score" > /proc/self/oom_score_adj; exec "$@"',
            "ranked-shim",
            str(inherited_score),
            str(shim),
            *arguments,
        ]
    result = subprocess.run(
        command,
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
    target = max(0, base_score) + 5
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: str(target)})
    assert run.score == target, run.result.stdout
    assert not run.report.exists(), "a successful raise reports nothing"


def test_a_probe_is_not_ranked(tmp_path: Path, base_score: int) -> None:
    """A hashing probe runs no compile, so it keeps the score it inherited."""
    run = _run(tmp_path, PROBE, {OOM_VARIABLE: str(max(0, base_score) + 5)})
    assert run.score == base_score, run.result.stdout


def test_an_equal_score_is_not_reported_as_a_refusal(
    tmp_path: Path, base_score: int
) -> None:
    """A score at or above the request is left alone, because lowering needs privilege."""
    # The shim ignores a negative target, so both sides start from zero or above.
    score = max(0, base_score)
    run = _run(
        tmp_path,
        COMPILE,
        {OOM_VARIABLE: str(score), "_TEST_INHERITED_SCORE": str(score)},
    )
    assert run.score == score, run.result.stdout
    assert not run.report.exists(), "an already-ranked compile is not a failure"


def test_a_higher_inherited_score_is_not_reported_as_a_refusal(
    tmp_path: Path, base_score: int
) -> None:
    """A lower request leaves a higher inherited score and report untouched."""
    floor = max(0, base_score)
    inherited = floor + 5
    run = _run(
        tmp_path,
        COMPILE,
        {OOM_VARIABLE: str(floor + 1), "_TEST_INHERITED_SCORE": str(inherited)},
    )

    assert run.score == inherited, run.result.stdout
    assert not run.report.exists(), "an already-higher score is not a refusal"


@_PROPERTY_SETTINGS
@given(
    data=st.data(),
    requested=st.integers(min_value=0, max_value=1000),
)
def test_the_compile_score_is_the_maximum_of_inherited_and_requested(
    data: st.DataObject, requested: int
) -> None:
    """Across legal scores, the shim raises without ever lowering the child."""
    base_score = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    inherited = data.draw(st.integers(min_value=base_score, max_value=1000))
    with tempfile.TemporaryDirectory() as temporary:
        run = _run(
            Path(temporary),
            COMPILE,
            {OOM_VARIABLE: str(requested), "_TEST_INHERITED_SCORE": str(inherited)},
        )
        assert run.score == max(inherited, requested), run.result.stdout
        assert not run.report.exists(), "a legal score request is not a refusal"


def test_no_score_leaves_the_compile_unranked(tmp_path: Path, base_score: int) -> None:
    """Without the variable the shim behaves as it did before ranking."""
    run = _run(tmp_path, COMPILE, {})
    assert run.score == base_score, run.result.stdout


def test_a_refused_write_is_reported_without_changing_the_compile(
    tmp_path: Path, base_score: int
) -> None:
    """An out-of-range target is reported without changing the compiler result."""
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: OUT_OF_RANGE}, status=3)
    assert run.report.read_text(encoding="utf-8") == "invalid\n", (
        "the supervisor can classify an out-of-range score"
    )
    assert run.result.returncode == 3, "the compiler's own status is preserved"
    assert run.result.stderr == "compiler-stderr", (
        "the streams carry only the compiler's"
    )
    assert run.score == base_score, "the compile still ran, unranked"


@_PROPERTY_SETTINGS
@given(
    requested=st.integers(min_value=1001, max_value=10**100),
    leading_zeroes=st.integers(min_value=0, max_value=16),
)
@example(requested=1001, leading_zeroes=8)
def test_generated_out_of_range_scores_preserve_the_compile(
    requested: int, leading_zeroes: int
) -> None:
    """Every out-of-range decimal request is reported without touching the child."""
    base_score = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    requested_text = f"{'0' * leading_zeroes}{requested}"
    with tempfile.TemporaryDirectory() as temporary:
        run = _run(
            Path(temporary),
            COMPILE,
            {
                OOM_VARIABLE: requested_text,
                "_TEST_INHERITED_SCORE": str(base_score),
            },
            status=23,
        )
        assert run.report.read_text(encoding="utf-8") == "invalid\n", (
            "every refused decimal score has the bounded invalid reason"
        )
        assert run.score == base_score, "a refused request leaves the inherited score"
        assert run.result.stdout == f"score={base_score}\nleaked=0\n", (
            "the shim preserves compiler stdout and consumes its variables"
        )
        assert run.result.stderr == "compiler-stderr", (
            "shell diagnostics never enter compiler stderr"
        )
        assert run.result.returncode == 23, "the compiler's status is preserved"


def test_the_shim_variables_never_reach_the_compiler(
    tmp_path: Path, base_score: int
) -> None:
    """The variables are consumed, so nothing downstream can see or hash them."""
    run = _run(
        tmp_path,
        COMPILE,
        {
            OOM_VARIABLE: str(max(0, base_score) + 5),
            MARKER_VARIABLE: str(tmp_path / "marker"),
        },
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


@_PROPERTY_SETTINGS
@given(
    junk=st.tuples(
        st.text(alphabet=string.digits, max_size=8),
        st.sampled_from(("x", "-", "+", " ", "_", ":", "é")),
        st.text(alphabet=string.digits, max_size=8),
    ).map("".join)
)
def test_any_non_digit_score_text_is_ignored(
    junk: str,
) -> None:
    """Any non-digit character keeps the inherited score and writes no report."""
    base_score = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    with tempfile.TemporaryDirectory() as temporary:
        run = _run(Path(temporary), COMPILE, {OOM_VARIABLE: junk})
        assert run.score == base_score, run.result.stdout
        assert not run.report.exists(), "malformed input is not a refused score write"


def test_a_failed_report_write_preserves_compiler_output(
    tmp_path: Path,
) -> None:
    """Ranking diagnostics must never enter cached compiler output."""
    run = _run(
        tmp_path,
        COMPILE,
        {OOM_VARIABLE: OUT_OF_RANGE, OOM_REPORT_VARIABLE: "/dev/null/report"},
        status=7,
    )
    assert run.result.returncode == 7, "the compiler's status is preserved"
    assert run.result.stderr == "compiler-stderr", "only compiler diagnostics"


@pytest.mark.parametrize("leading_zeroes", [1, 8, 64])
def test_leading_zero_valid_score_uses_decimal_not_procfs_octal(
    tmp_path: Path, base_score: int, leading_zeroes: int
) -> None:
    """Normalize a valid target before either comparison or procfs writing."""
    requested = max(0, base_score) + 1
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: "0" * leading_zeroes + str(requested)})
    assert run.score == requested, "the compiler receives the decimal target"
    assert not run.report.exists(), "a normalized legal target is not a refusal"


@pytest.mark.parametrize("text", ["", "broken", "0x10", "-1"])
def test_malformed_score_does_not_rank_a_negative_inherited_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Leave malformed input inert after a negative score observation."""
    original = compiler_shim.shim_script

    def negative_reading(compiler: str) -> str:
        """Supply only the otherwise privileged negative read observation."""
        return original(compiler).replace(
            "read -r cur < /proc/self/oom_score_adj", "cur=-1"
        )

    monkeypatch.setattr(compiler_shim, "shim_script", negative_reading)
    inherited = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    run = _run(tmp_path, COMPILE, {OOM_VARIABLE: text})
    assert run.score == inherited, "a malformed target causes no write"
    assert not run.report.exists(), "ignored input creates no refusal evidence"
    assert run.result.stderr == "compiler-stderr", "only the compiler writes stderr"


@pytest.mark.parametrize("status", [0, 7])
def test_a_valid_score_write_refusal_preserves_compiler_output_and_status(
    tmp_path: Path, base_score: int, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Use a deterministic unwritable destination for a valid score request."""
    blocked = tmp_path / "score-directory"
    blocked.mkdir()
    original = compiler_shim.shim_script

    def refused_write(compiler: str) -> str:
        """Redirect only the score write, preserving its real failure handling."""
        return original(compiler).replace(
            "> /proc/self/oom_score_adj", "> " + shlex.quote(str(blocked))
        )

    monkeypatch.setattr(compiler_shim, "shim_script", refused_write)
    run = _run(
        tmp_path, COMPILE, {OOM_VARIABLE: str(max(0, base_score) + 1)}, status=status
    )
    assert run.score == base_score, "the refused write leaves the inherited score"
    assert run.report.read_bytes() == b"other\n", "classify an actual write refusal"
    assert run.result.returncode == status, "preserve compiler status"
    assert run.result.stderr == "compiler-stderr", "keep shim diagnostics out of stderr"
    assert "leaked=0" in run.result.stdout, (
        "preserve compiler output without internal variables"
    )
