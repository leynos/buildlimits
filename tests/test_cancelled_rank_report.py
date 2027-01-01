"""Observe detached refusal evidence after the cached owner is cancelled."""

import typing as typ
from pathlib import Path

from concrete_rustc import concrete_rustc
from ranking_test_helpers import ranking_harness

from buildlimits.admission import CachePermission
from buildlimits.compiler_shim import OOM_REPORT_VARIABLE
from buildlimits.effects import Exit

if typ.TYPE_CHECKING:
    import pytest
    from cache_recovery_harness import HarnessFactory
    from conftest import RecordingSink


def test_a_cancelled_request_does_not_hide_a_late_refusal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    recovery_harnesses: HarnessFactory,
    metric_sink: RecordingSink,
) -> None:
    """Poll detached evidence after cancellation and the cached scope empties."""
    harness = ranking_harness(recovery_harnesses, metric_sink)
    supervisor = harness.supervisor
    labels = supervisor.groups.labels
    plan = labels.prepare_and_compose(
        (str(concrete_rustc(tmp_path)), "-vV"), {}, "g1", "/"
    )
    report = Path(plan.env[OOM_REPORT_VARIABLE])
    supervisor.admission.cached = True
    supervisor.admission.submit(1)
    supervisor.admission.token_arrived(b"+", cache_permitted=CachePermission.PERMITTED)
    owner = supervisor.admission.groups["g1"]
    assert owner.cached and owner.request_id == 1, "the composed cached owner exists"
    supervisor.admission.cancel(1)
    assert owner.cancelled, "cancellation marks the running owner"
    supervisor.admission.leader_exited("g1", Exit(code=0))
    supervisor.admission.group_emptied("g1")
    assert owner.state.name == "SERVER_DRAIN", "the cached scope is empty"
    report.write_text("other\n", encoding="utf-8")
    harness.tick()
    harness.tick()
    refusal = capsys.readouterr().err
    assert refusal.count("could not raise oom_score_adj") == 1, (
        "one late refusal after two polls"
    )
    (record,) = metric_sink.of_event("oom_rank_failure")
    assert record["BUILD_LIMITS_OOM_RANK_REFUSALS"] == "1", "count the late refusal"
    assert record["BUILD_LIMITS_OOM_RANK_REASON"] == "other", "bounded reason"
