"""Label diagnostics retain fresh gauges through an explicit metrics port."""

import typing as typ
from pathlib import Path
from types import SimpleNamespace

from conftest import RecordingSink

from buildlimits.admission_state import snapshot
from buildlimits.journal import Journal
from buildlimits.journal_success import Summaries
from buildlimits.metrics import Metrics
from buildlimits.oom_rank import warning_ranker
from buildlimits.supervisor_composition import label_setup
from buildlimits.supervisor_label_setup import LabelMetrics
from buildlimits.supervisor_rank_routing import rank_emitter

if typ.TYPE_CHECKING:
    from buildlimits.admission_state import Counts
    from buildlimits.config import SupervisorConfig
    from buildlimits.groups import Groups


def test_label_metric_reads_current_counts_only_when_emitting() -> None:
    """Construction is inert and each event reads the current admission gauges."""
    sink = RecordingSink()
    queue = [0]
    calls: list[int] = []

    def counts() -> Counts:
        """Observe the current queue rather than a captured snapshot."""
        calls.append(queue[0])
        return snapshot((), queue[0], 2)

    labels = LabelMetrics(Metrics(sink), counts)
    assert not calls, "port construction does not sample admission"
    labels.emit(
        "shim_rank_fallback",
        shim_rank_reason="compiler_unsupported",
        shim_rank_fallbacks=1,
    )
    queue[0] = 2
    labels.emit(
        "shim_rank_fallback",
        shim_rank_reason="compiler_unresolved",
        shim_rank_fallbacks=2,
    )
    assert calls == [0, 2], "sample once at each actual emission"
    assert [record["BUILD_LIMITS_QUEUED"] for record in sink.records] == ["0", "2"], (
        "forward the fresh snapshot through the validating port"
    )
    assert [record["BUILD_LIMITS_SHIM_RANK_REASON"] for record in sink.records] == [
        "compiler_unsupported",
        "compiler_unresolved",
    ], "retain event-specific fields"


def test_label_setup_uses_the_current_public_ports(tmp_path: Path) -> None:
    """Projection works without a private supervisor emission method."""
    sink = RecordingSink()
    owner = SimpleNamespace(
        settings=SimpleNamespace(
            cache_mode="sccache",
            socket_path=tmp_path / "supervisor.sock",
            compiler_oom_score_adj=650,
            journal_success_records="each",
        ),
        groups=SimpleNamespace(process_id=42, oom_ranker=warning_ranker()),
        summaries=Summaries.from_setting("each"),
        admission=SimpleNamespace(counts=lambda: snapshot((), 3, 4)),
        metrics=Metrics(sink),
    )
    setup = label_setup(
        typ.cast("SupervisorConfig", owner.settings),
        typ.cast("Groups", owner.groups),
        rank_emitter(owner.metrics, owner.admission.counts, owner.summaries),
        Journal().write,
    )
    assert setup is not None, "sccache has a label projection"
    setup.emit(
        "shim_rank_fallback",
        shim_rank_reason="compiler_unsupported",
        shim_rank_fallbacks=1,
    )
    (record,) = sink.records
    assert record["BUILD_LIMITS_QUEUED"] == "3", "attach the public count port"
    assert record["BUILD_LIMITS_CAPACITY"] == "4", "retain the current pool capacity"
