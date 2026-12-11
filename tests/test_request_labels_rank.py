"""Composing a cached request so its shim ranks the compile (ADR 016)."""

from pathlib import Path

import pytest
from concrete_rustc import concrete_rustc

from buildlimits import request_labels
from buildlimits.compiler_shim import (
    MARKER_VARIABLE,
    OOM_REPORT_VARIABLE,
    OOM_VARIABLE,
)
from buildlimits.effects import Exit
from buildlimits.request_labels import Ranking, RequestLabels


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the labeller's journal lines."""
    lines: list[str] = []
    monkeypatch.setattr(request_labels, "log", lines.append)
    return lines


def _labels(tmp_path: Path, *, is_recording: bool) -> RequestLabels:
    """Build a labeller that ranks at 650, recording or not."""
    runtime = tmp_path / "runtime"
    return RequestLabels(
        runtime,
        ranking=Ranking(650, runtime / "oom-rank.report"),
        is_recording=is_recording,
    )


@pytest.mark.parametrize(
    "is_recording", [True, False], ids=["recording", "ranking-only"]
)
def test_the_shim_is_told_the_score_and_where_to_report(
    tmp_path: Path, *, is_recording: bool
) -> None:
    """Both modes hand the shim its score; neither can leak a name into the key."""
    plan = _labels(tmp_path, is_recording=is_recording).compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {"A": "1"}, "g1"
    )

    assert plan.env[OOM_VARIABLE] == "650", plan.env
    assert plan.env[OOM_REPORT_VARIABLE].endswith("oom-rank.report"), plan.env
    assert plan.env["A"] == "1", "the caller's environment is preserved"
    assert not any(name.startswith("CARGO_") for name in plan.env), (
        "sccache hashes CARGO_* variables, so the shim's must stay outside them"
    )


def test_ranking_only_carries_no_marker_and_is_not_labelled(tmp_path: Path) -> None:
    """Without recording a request is ranked but not labelled."""
    plan = _labels(tmp_path, is_recording=False).compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {}, "g1"
    )

    assert MARKER_VARIABLE not in plan.env, "no marker without recording"
    assert not plan.is_labelled, "a ranked request is not an outcome label"
    assert Path(plan.argv[0]).name == "rustc", "the compiler is still the shim"


def test_a_callers_ranking_variables_are_never_forwarded(tmp_path: Path) -> None:
    """A caller cannot choose its own score or point the report elsewhere."""
    forged = {OOM_VARIABLE: "1", OOM_REPORT_VARIABLE: "/etc/passwd"}
    labels = RequestLabels(tmp_path / "runtime")

    plan = labels.compose((str(concrete_rustc(tmp_path)), "-vV"), forged, "g1")

    assert OOM_VARIABLE not in plan.env, "no ranking was configured"
    assert OOM_REPORT_VARIABLE not in plan.env, "nor a report"


def test_ranking_only_does_no_file_system_work_until_a_request(tmp_path: Path) -> None:
    """A supervisor that records nothing creates no directory at start-up."""
    _labels(tmp_path, is_recording=False)

    assert not (tmp_path / "runtime").exists(), "construction is free of side effects"


def test_a_refused_write_is_journalled_once(tmp_path: Path, journal: list[str]) -> None:
    """The first refusal is visible, and a persistent one is not repeated."""
    labels = _labels(tmp_path, is_recording=False)
    plan = labels.compose((str(concrete_rustc(tmp_path)), "-vV"), {}, "g1")
    Path(plan.env[OOM_REPORT_VARIABLE]).write_text("unrankable\n", encoding="utf-8")

    first = labels.collect("g1", Exit(code=0))
    second = labels.collect("g2", Exit(code=0))

    assert first is None, "a ranking-only source has no evidence"
    assert second is None, "a ranking-only source has no evidence"
    assert len(journal) == 1, "the second refusal is not repeated"
    assert "650" in journal[0], "the line names the score it wanted"
    assert "keep the cache server's score" in journal[0], "and what the compile keeps"


def test_a_report_from_an_earlier_supervisor_is_not_trusted(
    tmp_path: Path, journal: list[str]
) -> None:
    """A stale report is cleared by the first request, never reported as new."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "oom-rank.report").write_text("unrankable\n", encoding="utf-8")
    labels = _labels(tmp_path, is_recording=False)

    labels.collect("g0", Exit(code=0))
    labels.compose((str(concrete_rustc(tmp_path)), "-vV"), {}, "g1")
    labels.collect("g1", Exit(code=0))

    assert not journal, journal


def test_an_unwrappable_compiler_is_journalled_once(
    tmp_path: Path, journal: list[str]
) -> None:
    """A compile that cannot be routed through the shim says why, once."""
    labels = _labels(tmp_path, is_recording=False)

    plan = labels.compose(("rustc-missing", "-vV"), {}, "g1")
    labels.compose(("rustc-missing", "-vV"), {}, "g2")

    assert OOM_VARIABLE not in plan.env, "an unwrapped request carries no ranking"
    reasons = [line for line in journal if "compiler_unsupported" in line]
    assert len(reasons) == len(journal) == 1, "one line, naming the reason, once"


def test_a_labeller_that_does_not_rank_stays_silent(
    tmp_path: Path, journal: list[str]
) -> None:
    """Recording alone, as before this change, journals nothing about ranking."""
    labels = RequestLabels(tmp_path / "runtime")

    labels.compose(("rustc-missing", "-vV"), {}, "g1")

    assert not journal, journal
