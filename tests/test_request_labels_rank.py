"""Composing a cached request so its shim ranks the compile (ADR 016)."""

import concurrent.futures
import subprocess
import tempfile
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from concrete_rustc import concrete_rustc
from hypothesis import given, settings
from hypothesis import strategies as st

from buildlimits.compiler_shim import (
    MARKER_VARIABLE,
    OOM_REPORT_VARIABLE,
    OOM_VARIABLE,
)
from buildlimits.effects import Exit
from buildlimits.journal import Journal
from buildlimits.metrics import Metrics
from buildlimits.oom_rank import warning_ranker
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import LabelPolicy, RankingOnly, RequestLabels
from buildlimits.supervisor_composition import outcome_wiring

if typ.TYPE_CHECKING:
    from cache_recovery_harness import HarnessFactory
    from conftest import RecordingSink


@pytest.fixture
def journal() -> list[str]:
    """Collect diagnostics through an explicitly injected sink."""
    return []


def _labels(
    tmp_path: Path, *, is_recording: bool, sink: list[str] | None = None
) -> RequestLabels | RankingOnly:
    """Build a labeller that ranks at 650, recording or not."""
    runtime = tmp_path / "runtime"
    reporter = None if sink is None else RefusalReporter(650, None, sink.append)
    ranking = Ranking(650, runtime / "oom-rank.report", reporter=reporter)
    if is_recording:
        return RequestLabels(runtime, 4242, policy=LabelPolicy(ranking=ranking))
    return RankingOnly(runtime, ranking=ranking)


@pytest.mark.parametrize(
    "is_recording", [True, False], ids=["recording", "ranking-only"]
)
def test_the_shim_is_told_the_score_and_where_to_report(
    tmp_path: Path, *, is_recording: bool
) -> None:
    """Both modes hand the shim its score; neither can leak a name into the key."""
    plan = _labels(tmp_path, is_recording=is_recording).prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {"A": "1"}, "g1", "/"
    )

    assert plan.env[OOM_VARIABLE] == "650", plan.env
    assert plan.env[OOM_REPORT_VARIABLE].endswith("oom-rank.report"), plan.env
    assert plan.env["A"] == "1", "the caller's environment is preserved"
    assert not any(name.startswith("CARGO_") for name in plan.env), (
        "sccache hashes CARGO_* variables, so the shim's must stay outside them"
    )


def test_ranking_only_carries_no_marker_and_is_not_labelled(tmp_path: Path) -> None:
    """Without recording a request is ranked but not labelled."""
    plan = _labels(tmp_path, is_recording=False).prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {}, "g1", "/"
    )

    assert MARKER_VARIABLE not in plan.env, "no marker without recording"
    assert not plan.is_labelled, "a ranked request is not an outcome label"
    assert Path(plan.argv[0]).name == "rustc", "the compiler is still the shim"


@pytest.mark.parametrize(
    "is_recording", [True, False], ids=["recording", "ranking-only"]
)
def test_configured_ranking_replaces_forged_variables(
    tmp_path: Path, *, is_recording: bool
) -> None:
    """With ranking on, the shim gets the supervisor's score and report."""
    forged = {OOM_VARIABLE: "1", OOM_REPORT_VARIABLE: "/etc/passwd"}
    plan = _labels(tmp_path, is_recording=is_recording).prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), forged, "g1", "/"
    )

    assert plan.env[OOM_VARIABLE] == "650", "the configured score"
    assert plan.env[OOM_REPORT_VARIABLE] == str(
        tmp_path / "runtime" / "oom-rank.report"
    ), "the configured report"


def test_a_callers_ranking_variables_are_never_forwarded(tmp_path: Path) -> None:
    """A caller cannot choose its own score or point the report elsewhere."""
    forged = {OOM_VARIABLE: "1", OOM_REPORT_VARIABLE: "/etc/passwd"}
    labels = RequestLabels(tmp_path / "runtime", 4242)

    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), forged, "g1", "/"
    )

    assert OOM_VARIABLE not in plan.env, "no ranking was configured"
    assert OOM_REPORT_VARIABLE not in plan.env, "nor a report"


def test_ranking_only_does_no_file_system_work_until_a_request(tmp_path: Path) -> None:
    """A supervisor that records nothing creates no directory at start-up."""
    _labels(tmp_path, is_recording=False).start()

    assert not (tmp_path / "runtime").exists(), "neither step touches the disk"


def _prepared_report(
    tmp_path: Path, *, sink: list[str] | None = None
) -> tuple[RequestLabels | RankingOnly, Path]:
    """Prepare a ranking-only request and its advertised report.

    Returns
    -------
    tuple[RequestLabels | RankingOnly, Path]
        The collector and the report a concrete compiler would populate.
    """
    labels = _labels(tmp_path, is_recording=False, sink=sink)
    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {}, "g1", "/"
    )
    report = Path(plan.env[OOM_REPORT_VARIABLE])
    return labels, report


@pytest.mark.parametrize("timing", ["before_exit", "after_exit", "supervisor_tick"])
def test_a_refused_write_is_journalled_once(
    tmp_path: Path, journal: list[str], recovery_harnesses: HarnessFactory, timing: str
) -> None:
    """Observe refusals both at collection and after detached work outlives it."""
    labels, report = _prepared_report(tmp_path, sink=journal)
    if timing == "before_exit":
        report.write_text("unrankable\n", encoding="utf-8")
    first = labels.take("g1", Exit(code=0))
    assert first is None, "a ranking-only source has no evidence"
    assert not journal, "taking marker evidence does not poll the ranking channel"
    if timing == "before_exit":
        labels.report_refusals()
        second = labels.take("g2", Exit(code=0))
        assert second is None, "later collections must also remain unlabelled"
    else:
        report.write_text("unrankable\n", encoding="utf-8")
        if timing == "supervisor_tick":
            harness = recovery_harnesses.build()
            harness.supervisor.groups.labels = labels
            harness.tick()
        else:
            labels.report_refusals()
            labels.report_refusals()

    (refusal,) = journal
    assert refusal == (
        "the compiler shim could not raise oom_score_adj to 650 "
        "(reason=other, refusals=1); cache-miss compiles keep the cache "
        "server's score (not logged again)"
    ), "one warning with the observed count and no group identity"


@pytest.mark.parametrize("removable", [True, False], ids=["file", "directory"])
def test_a_report_from_an_earlier_supervisor_is_not_trusted(
    tmp_path: Path, journal: list[str], *, removable: bool
) -> None:
    """A stale report may disable reporting but never proves a new refusal."""
    report = tmp_path / "runtime" / "oom-rank.report"
    if removable:
        report.parent.mkdir()
        report.write_text("unrankable\n", encoding="utf-8")
    else:
        report.mkdir(parents=True)
    labels = _labels(tmp_path, is_recording=False, sink=journal)
    labels.take("g0", Exit(code=0))
    labels.prepare_and_compose((str(concrete_rustc(tmp_path)), "-vV"), {}, "g1", "/")
    labels.take("g1", Exit(code=0))
    labels.report_refusals()

    if removable:
        assert not journal, journal
    else:
        (warning,) = journal
        assert "report channel" in warning, journal
        assert "could not raise" not in warning, "the old report proves no new refusal"


def test_an_unwrappable_compiler_is_journalled_once(
    tmp_path: Path, journal: list[str]
) -> None:
    """A compile that cannot be routed through the shim says why, once."""
    labels = _labels(tmp_path, is_recording=False, sink=journal)

    plan = labels.prepare_and_compose(("rustc-missing", "-vV"), {}, "g1", "/")
    labels.prepare_and_compose(("rustc-missing", "-vV"), {}, "g2", "/")

    assert OOM_VARIABLE not in plan.env, "an unwrapped request carries no ranking"
    reasons = [line for line in journal if "compiler_unsupported" in line]
    assert len(reasons) == len(journal) == 1, "one line, naming the reason, once"


def test_a_labeller_that_does_not_rank_stays_silent(tmp_path: Path) -> None:
    """Recording alone neither ranks a wrapped compile nor reports a refusal."""
    labels = RequestLabels(tmp_path / "runtime", 4242)

    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {}, "g1", "/"
    )

    assert plan.is_labelled, "the compiler is wrapped, so ranking could apply"
    assert OOM_VARIABLE not in plan.env, "the shim is given no score"
    assert OOM_REPORT_VARIABLE not in plan.env, "and no report to write"
    assert labels.report_refusals() is None, "nothing to poll and no fault"


def test_channel_recovery_does_not_hide_a_refusal(
    tmp_path: Path, journal: list[str]
) -> None:
    """A channel warning and a later refusal have independent lifetimes."""
    labels = _labels(tmp_path, is_recording=False, sink=journal)
    report = tmp_path / "runtime" / "oom-rank.report"
    report.mkdir(parents=True)
    argv = (str(concrete_rustc(tmp_path)), "-vV")
    for group in ("g1", "g2"):
        plan = labels.prepare_and_compose(argv, {}, group, "/")
        assert not plan.env[OOM_REPORT_VARIABLE], "disable the stale channel"
    report.rmdir()
    restored = labels.prepare_and_compose(argv, {}, "g3", "/")
    assert restored.env[OOM_REPORT_VARIABLE] == str(report), "channel restored"
    labels.report_refusals()
    assert len(journal) == 1 and "report channel" in journal[0], journal
    report.write_text("unrankable\n", encoding="ascii")
    labels.report_refusals()
    labels.report_refusals()
    warning, refusal = journal
    assert "report channel" in warning, warning
    assert "could not raise" in refusal, refusal


def test_a_refusal_survives_a_full_report_after_preparation(
    tmp_path: Path, journal: list[str]
) -> None:
    """A failed append still signals one refusal without caching a diagnostic."""
    runtime = tmp_path / "runtime"
    report = runtime / "rank.report"
    ranking = Ranking(5000, report, RefusalReporter(5000, None, journal.append))
    labels = RankingOnly(runtime, ranking=ranking)
    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "--out-dir", "out"), {}, "g1", "/"
    )
    report.unlink()
    report.symlink_to("/dev/full")
    result = subprocess.run(
        plan.argv, env=plan.env, timeout=10, capture_output=True, check=False
    )
    assert result.returncode == 0, "the compile still runs"
    assert not result.stderr, "no cacheable diagnostic"
    labels.report_refusals()
    labels.report_refusals()
    (warning,) = journal
    assert "could not raise" in warning, warning


@pytest.mark.parametrize("missing", ["reserve", "report", "both"])
def test_partial_channel_loss_preserves_refusal_evidence(
    tmp_path: Path, journal: list[str], missing: str
) -> None:
    """Only an observed refusal triggers a warning, even after file loss."""
    labels, report = _prepared_report(tmp_path, sink=journal)
    reserve = Ranking(650, report).reserve
    if missing in {"reserve", "both"}:
        reserve.unlink()
    if missing in {"report", "both"}:
        report.unlink()
    labels.report_refusals()
    assert not journal, "losing a channel alone is not evidence of refusal"
    match missing:
        case "reserve":
            report.write_text("unrankable\n", encoding="ascii")
        case "report":
            reserve.write_bytes(b"")
    labels.report_refusals()
    labels.report_refusals()
    assert len(journal) == int(missing != "both"), "report surviving evidence once"


@settings(max_examples=30)
@given(
    actions=st.lists(
        st.sampled_from(("compose", "take", "poll", "refuse")), max_size=25
    )
)
def test_one_warning_per_supervisor(actions: list[str]) -> None:
    """Any order of launches, collections and late reports yields one warning at most."""
    warning: list[str] = []
    with tempfile.TemporaryDirectory() as root:
        directory = Path(root)
        labels, report = _prepared_report(directory, sink=warning)
        compiler = concrete_rustc(directory / "second")
        for action in actions:
            match action:
                case "compose":
                    labels.prepare_and_compose((str(compiler), "-vV"), {}, "g2", "/")
                case "take":
                    labels.take("g2", Exit(code=0))
                case "refuse":
                    with report.open("ab") as stream:
                        stream.write(b"other\n")
                case "poll":
                    labels.report_refusals()
        labels.report_refusals()
        assert len(warning) == int("refuse" in actions), (
            "one warning per observed refusal"
        )


def test_concurrent_misses_append_independent_refusals(
    tmp_path: Path, journal: list[str]
) -> None:
    """Each failed shim appends one complete record without clobbering its peers."""
    ranker = warning_ranker()
    report = tmp_path / "miss.report"
    labels = RankingOnly(
        tmp_path,
        ranking=Ranking(
            5000, report, reporter=RefusalReporter(5000, ranker, journal.append)
        ),
    )
    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "--out-dir", "out"), {}, "g1", "/"
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        runs = [
            pool.submit(
                subprocess.run,
                plan.argv,
                env=plan.env,
                timeout=10,
                capture_output=True,
                check=True,
            )
            for _ in range(4)
        ]
        assert all(not run.result().stderr for run in runs), "no cacheable stderr"
    assert report.read_bytes() == b"invalid\n" * 4, "one append per refusal"
    labels.report_refusals()
    labels.report_refusals()
    assert ranker.failures == 4, "the cursor consumes each refusal once"
    [warning] = journal
    assert "reason=invalid, refusals=1" in warning, "only the first refusal warns"


@pytest.mark.parametrize("case", [(b"invalid\n", "invalid"), (b"secret\n", "other")])
def test_miss_refusal_reaches_the_launch_observer(
    recovery_harnesses: HarnessFactory,
    metric_sink: RecordingSink,
    case: tuple[bytes, str],
) -> None:
    """A cache refusal joins the launch failure count once, even on later ticks."""
    payload, reason = case
    harness = recovery_harnesses.build()
    supervisor = harness.supervisor
    supervisor.metrics = Metrics(metric_sink)
    ranker = supervisor.groups.oom_ranker
    ranker.proc_root = supervisor.settings.socket_path.parent / "empty-proc"
    ranker.log = launch_warning = mock.Mock()
    (_, labels), _setup = outcome_wiring(supervisor, Journal())
    supervisor.groups.labels = labels
    compiler = concrete_rustc(supervisor.settings.socket_path.parent / "compiler")
    plan = labels.prepare_and_compose((str(compiler), "-vV"), {}, "g1", "/")
    report = Path(plan.env[OOM_REPORT_VARIABLE])
    report.write_bytes(payload)
    harness.tick()
    with report.open("ab") as stream:
        stream.write(b"other\n")
    harness.tick()
    harness.tick()
    record, second = metric_sink.of_event("oom_rank_failure")
    assert second["BUILD_LIMITS_OOM_RANK_REFUSALS"] == "2", "count later misses"
    assert record["BUILD_LIMITS_OOM_RANK_REASON"] == reason, "closed reason"
    assert record["BUILD_LIMITS_OOM_RANK_REFUSALS"] == "1", "shared running count"
    assert "secret" not in str(record), "no report text reaches metrics"
    assert not ranker.rank(1, 800, group_id="g2"), "missing launch score"
    launch_warning.assert_called_once()
    latest = metric_sink.of_event("oom_rank_failure")[-1]
    assert latest["BUILD_LIMITS_OOM_RANK_REFUSALS"] == "3", "shared launch count"
