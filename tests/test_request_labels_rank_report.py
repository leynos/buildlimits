"""Bounded sccache refusal-report polling and saturation tests."""

import subprocess
from pathlib import Path

from concrete_rustc import concrete_rustc

from buildlimits.oom_rank import warning_ranker
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import RankingOnly


def test_saturated_report_never_limits_the_compiler(tmp_path: Path) -> None:
    """Polls count every bounded record across the read boundary and saturation."""
    report = tmp_path / "rank.report"
    observed: list[str] = []
    ranker = warning_ranker(
        failure_observer=lambda reason, _count: observed.append(reason)
    )
    warning: list[str] = []
    labels = RankingOnly(
        tmp_path,
        ranking=Ranking(
            5000, report, reporter=RefusalReporter(5000, ranker, warning.append)
        ),
    )
    compiler = concrete_rustc(tmp_path)
    compiler.write_text(
        "#!/bin/sh\nprintf '%2048s' x > \"$artefact\"\n", encoding="ascii"
    )
    artefact = tmp_path / "out"
    plan = labels.prepare_and_compose(
        (str(compiler), "--out-dir", "out"), {"artefact": str(artefact)}, "g1", "/"
    )
    report.write_bytes(
        b"invalid\n" * 63
        + b"other\n"
        + b"in"
        + b"valid\n"
        + b"other\n" * 3
        + b"invalid\n" * 61
    )
    assert report.stat().st_size == 1024, "the split record straddles the read boundary"

    result = subprocess.run(
        plan.argv, env=plan.env, timeout=10, capture_output=True, check=False
    )
    assert result.returncode == 0 and not result.stderr, result
    assert artefact.stat().st_size == 2048, "the writer limit never reaches compiler"
    labels.report_refusals()
    assert ranker.failures == 65, "the first half and one reserve are observed"
    labels.report_refusals()
    assert ranker.failures == 130, "the second half is counted across the boundary"
    labels.report_refusals()
    assert ranker.failures == 130, "later polls do not count records twice"
    assert observed.count("invalid") == 125, "a split invalid record keeps its reason"
    assert observed.count("other") == 5, "other records and the reserve are counted"
    (message,) = warning
    assert "reason=invalid, refusals=1" in message, (
        "the first warning preserves the decoded refusal reason and count"
    )
