"""Composition supplies one warning destination across each label policy."""

from pathlib import Path

import pytest
from concrete_rustc import concrete_rustc

from buildlimits.oom_rank import warning_ranker
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import LabelPolicy, RankingOnly, RequestLabels
from buildlimits.supervisor_label_setup import LabelSetup
from buildlimits.supervisor_outcome_setup import start_labels


@pytest.mark.parametrize("kind", ["ranking", "ranking-only", "recording"])
def test_sources_use_the_injected_reporter_destination(
    tmp_path: Path, kind: str
) -> None:
    """One owner receives the single warning through the injected reporter."""
    messages: list[str] = []
    reporter = RefusalReporter(650, None, messages.append)
    ranking = Ranking(650, tmp_path / "report", reporter=reporter)
    match kind:
        case "ranking-only":
            labels = RankingOnly(tmp_path, ranking=ranking)
        case "recording":
            labels = RequestLabels(
                tmp_path,
                42,
                policy=LabelPolicy(ranking=ranking),
            )
        case _:
            labels = None
    if labels is None:
        ranking.prepare_request({})
    else:
        labels.prepare_and_compose((str(concrete_rustc(tmp_path)),), {}, "g1", "/")
    ranking.report.write_bytes(b"invalid\nother\n")
    ranking.report_refusals()
    ranking.report_refusals()
    (message,) = messages
    assert "reason=invalid" in message, "deliver the first refusal through the sink"


def test_startup_warning_and_replacement_use_the_same_injected_sink(
    tmp_path: Path,
) -> None:
    """Marker-start failure and later ranking refusals share one explicit port."""
    messages: list[str] = []
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "markers").touch()
    setup = LabelSetup(
        runtime, 650, 42, warning_ranker(), lambda *_a, **_kw: None, messages.append
    )
    labels = start_labels(RequestLabels(runtime, 42), setup)
    launch = labels.prepare_and_compose((str(concrete_rustc(tmp_path)),), {}, "g1", "/")
    assert not launch.is_labelled, "marker failure leaves ranking-only operation"
    report = runtime / "oom-rank.report"
    report.write_bytes(b"other\nother\n")
    labels.report_refusals()
    startup, refusal = messages
    assert "preparing markers" in startup, "startup used the supplied sink"
    assert "could not raise" in refusal, "the replacement retained that sink"
