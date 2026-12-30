"""Exercise Linux scope control and failure-isolated drain observations.

Real Groups and Scopes run through scripted cgroup operations and recording
sinks. Assertions preserve admission's token authority, deadlines and cleanup.
"""

import errno
import typing as typ
from pathlib import Path
from unittest import mock

import pytest

from buildlimits import cgroups
from buildlimits.admission import Group, GroupState
from buildlimits.config import SupervisorConfig
from buildlimits.drain_metrics import DrainMetrics
from buildlimits.group_control import Population
from buildlimits.group_scope import Scopes
from buildlimits.groups import Running
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from conftest import RecordingSink

    from buildlimits.groups import Groups
    from buildlimits.launch import HeldChild
    from buildlimits.metrics import Metrics


@pytest.fixture
def now() -> list[float]:
    """Supply a mutable monotonic sample shared by group deadlines."""
    return [0.0]


@pytest.fixture
def supervisor(metrics: Metrics, now: list[float]) -> cabc.Iterator[Supervisor]:
    """Provide one real admitted draining group over inert child ownership."""
    instance = Supervisor(
        SupervisorConfig(cache_mode="direct"),
        clock=lambda: now[0],
        telemetry=SupervisorTelemetry(metrics=metrics),
    )
    instance.admission.groups["g1"] = Group(
        "g1", 1, b"a", False, state=GroupState.DRAINING
    )
    instance.groups.running["g1"] = Running(
        "g1", 1, Path("/secret/scope"), typ.cast("HeldChild", object())
    )
    yield instance
    instance.selector.close()


def test_group_calls_preserve_pending_work_and_escalation_deadlines(
    monkeypatch: pytest.MonkeyPatch,
    supervisor: Supervisor,
    now: list[float],
    metric_sink: RecordingSink,
) -> None:
    """Termination success never proves empty scope or returns a token."""
    controls: list[tuple[Path, bool]] = []
    populated = [True]

    def terminate(path: Path, *, force: bool) -> None:
        """Record the actual bounded control operation once."""
        controls.append((path, force))

    monkeypatch.setattr(cgroups, "terminate", terminate)
    monkeypatch.setattr(cgroups, "is_populated", lambda _path: populated[0])
    supervisor.groups.terminate("g1")
    running = supervisor.groups.running["g1"]
    assert running.kill_at == pytest.approx(supervisor.settings.cancel_grace_seconds), (
        "termination retains the original escalation deadline"
    )
    now[0] = supervisor.settings.cancel_grace_seconds
    assert supervisor.groups.signal_due_and_observe_empty({"g1"}) == [], (
        "populated scopes remain held"
    )
    assert [force for _path, force in controls] == [False, True], (
        "one termination and one due escalation reach the OS boundary"
    )
    assert running.kill_at is None, "successful escalation clears its old deadline"
    populated[0] = False
    assert supervisor.groups.signal_due_and_observe_empty({"g1"}) == ["g1"], (
        "verified empty scopes report"
    )
    assert supervisor.admission.tokens_held() == 1, (
        "only admission can return the token"
    )
    records = metric_sink.records
    assert [record["BUILD_LIMITS_DRAIN_OPERATION"] for record in records] == [
        "terminate",
        "escalate",
        "empty_check",
        "empty_check",
    ], "observations follow actual operation order"
    assert records[2]["BUILD_LIMITS_DRAIN_STATE"] == "pending", (
        "a populated scope is ordinary live work"
    )
    assert records[2]["BUILD_LIMITS_DRAIN_FAILURES"] == "0", (
        "pending live work is not a failed emptiness probe"
    )
    assert "secret" not in str(records), "scope paths never enter observations"


@pytest.mark.parametrize(
    "case",
    [
        ("terminate", False, lambda groups: groups.terminate("g1")),
        ("escalate", True, lambda groups: groups.signal_due_and_observe_empty(set())),
    ],
)
def test_group_faults_preserve_errors_and_recover_after_real_success(
    monkeypatch: pytest.MonkeyPatch,
    supervisor: Supervisor,
    metric_sink: RecordingSink,
    case: tuple[str, bool, cabc.Callable[[Groups], object]],
) -> None:
    """A failed control call retains its scope and recovers only after OS success."""
    operation, expected_force, action = case
    failure = OSError(errno.EIO, "secret control failure")
    calls: list[tuple[Path, bool]] = []

    def terminate(path: Path, *, force: bool) -> None:
        """Fail the first actual control call and succeed on its retry."""
        calls.append((path, force))
        if len(calls) == 1:
            raise failure

    monkeypatch.setattr(cgroups, "terminate", terminate)
    running = supervisor.groups.running["g1"]
    running.kill_at = 0.0
    with pytest.raises(OSError, match="secret control failure") as caught:
        action(supervisor.groups)
    assert caught.value is failure, "observation must preserve the original exception"
    assert supervisor.admission.tokens_held() == 1, "faults cannot reclaim a token"
    action(supervisor.groups)
    selected = [
        record
        for record in metric_sink.records
        if record["BUILD_LIMITS_DRAIN_OPERATION"] == operation
    ]
    assert [record["BUILD_LIMITS_DRAIN_STATE"] for record in selected] == [
        "failed",
        "recovered",
    ], "only successful control calls clear their own observation faults"
    assert selected[0]["BUILD_LIMITS_DRAIN_REASON"] == "os_error", (
        "the reason category excludes arbitrary exception content"
    )
    assert calls == [(running.scope_dir, expected_force)] * 2, (
        "both actual calls retain the exact scope, force and single-action count"
    )
    assert "secret" not in str(selected), "raw control errors never enter fields"


def test_empty_check_recovers_only_after_verified_empty_scope(
    monkeypatch: pytest.MonkeyPatch,
    supervisor: Supervisor,
    metric_sink: RecordingSink,
) -> None:
    """A successful but populated check cannot clear a previous probe fault."""
    cause = RuntimeError("secret original cause")
    failure = OSError(errno.EIO, "secret probe fault")
    failure.__cause__ = cause
    outcomes: list[bool | OSError] = [failure, True, False]
    calls: list[Path] = []

    def populated(path: Path) -> bool:
        """Raise once, report live work, then verify emptiness."""
        calls.append(path)
        outcome = outcomes.pop(0)
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    monkeypatch.setattr(cgroups, "is_populated", populated)
    with pytest.raises(OSError, match="secret probe fault") as caught:
        supervisor.groups.signal_due_and_observe_empty({"g1"})
    assert caught.value is failure and caught.value.__cause__ is cause, (
        "probe observations preserve the original exception and chained cause"
    )
    assert supervisor.groups.signal_due_and_observe_empty({"g1"}) == [], (
        "live work remains pending"
    )
    assert supervisor.groups.signal_due_and_observe_empty({"g1"}) == ["g1"], (
        "empty verification completes"
    )
    assert [record["BUILD_LIMITS_DRAIN_STATE"] for record in metric_sink.records] == [
        "failed",
        "pending",
        "recovered",
    ], "actual empty verification is the sole recovery boundary"
    assert supervisor.admission.tokens_held() == 1, (
        "only admission can release the token"
    )

    assert calls == [supervisor.groups.running["g1"].scope_dir] * 3, (
        "each actual probe runs once on the original scope"
    )
    assert metric_sink.records[0]["BUILD_LIMITS_DRAIN_REASON"] == "os_error", (
        "failed probes retain their fixed OS-error category"
    )
    assert "secret" not in str(metric_sink.records), (
        "probe error messages and causes never enter bounded fields"
    )


def test_removed_scope_cannot_receive_a_late_signal(supervisor: Supervisor) -> None:
    """Resolve the live registry at dispatch, even for an earlier control pass."""
    groups = supervisor.groups
    scopes = Scopes(groups.running, groups.drain_metrics)
    groups.running.pop("g1")
    with pytest.raises(KeyError, match="g1"):
        scopes.signal_scope("g1", force=True)
    with pytest.raises(KeyError, match="g1"):
        scopes.population("g1")


def test_scope_adapter_uses_shimmed_cgroup_files(tmp_path: Path) -> None:
    """The Linux adapter reads population and force controls at its scope path."""
    scope_dir = tmp_path / "buildlimits-1-g1.scope"
    scope_dir.mkdir()
    (scope_dir / "cgroup.procs").write_text("4194305\n", encoding="ascii")
    events = scope_dir / "cgroup.events"
    events.write_text("populated 1\n", encoding="ascii")
    running = Running("g1", 1, scope_dir, typ.cast("HeldChild", object()))
    scopes = Scopes({"g1": running}, DrainMetrics())

    scopes.signal_scope("g1", force=False)
    scopes.signal_scope("g1", force=True)
    assert (scope_dir / "cgroup.kill").read_text(encoding="ascii") == "1", (
        "force termination uses the kernel's group-wide control"
    )
    assert scopes.population("g1") is Population.POPULATED, (
        "a populated control file retains the group"
    )

    events.write_text("populated 0\n", encoding="ascii")
    assert scopes.population("g1") is Population.EMPTY, (
        "an empty control file is verified through the adapter"
    )
    events.write_text("populated unknown\n", encoding="ascii")
    with pytest.raises(OSError, match="invalid cgroup population observation"):
        scopes.population("g1")


def test_retry_and_cleanup_share_the_original_owner(
    supervisor: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry once before grace, then release the original child at shutdown.

    This exercises the public Groups retry and cleanup methods with the real
    Scopes adapter. Only cgroups.terminate is replaced because it is the
    final Linux signalling boundary. Recording the path there verifies that
    retries retain the original registered scope and child ownership without
    sending a signal to a host process.
    """
    groups = supervisor.groups
    signals: list[Path] = []
    closed: list[str] = []

    def terminate(path: Path, *, force: bool) -> None:
        """Observe the ordinary signal without contacting Linux."""
        assert not force, "a retry during grace cannot escalate"
        signals.append(path)

    class Child:
        """Record shutdown cleanup on the registered child."""

        @staticmethod
        def close() -> None:
            """Count close calls for this child."""
            closed.append("g1")

    running = groups.running["g1"]
    running.child = typ.cast("HeldChild", Child())
    monkeypatch.setattr(cgroups, "terminate", terminate)
    groups.retry_termination("g1")
    groups.retry_termination("g1")
    assert signals == [running.scope_dir], "one retry arms the deadline"
    groups.close_children()
    assert closed == ["g1"], "one close per outstanding child"


def test_shutdown_attempts_every_close_on_failure(supervisor: Supervisor) -> None:
    """One broken child must not strand its siblings' descriptors."""
    closed: list[str] = []

    class Child:
        """Fail the middle close in either traversal direction."""

        def __init__(self, name: str) -> None:
            """Remember the owner observed at shutdown."""
            self.name = name

        def close(self) -> None:
            """Record even the attempt that raises."""
            closed.append(self.name)
            if self.name == "g2":
                raise OSError("close failed")

    groups = supervisor.groups
    for number, name in enumerate(("g1", "g2", "g3"), start=1):
        groups.running[name] = Running(
            name, number, Path("/scope") / name, typ.cast("HeldChild", Child(name))
        )
    with pytest.raises(OSError, match="close failed"):
        groups.close_children()
    assert closed == ["g3", "g2", "g1"], (
        "every child closes once after the first callback failure"
    )


def test_scope_query_preserves_signals_registry_and_deadline(
    supervisor: Supervisor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct scope query preserves its armed deadline and resource registry."""
    groups = supervisor.groups
    running = groups.running["g1"]
    running.kill_at = 0.0
    before = dict(groups.running)
    held = supervisor.admission.tokens_held()
    signal = mock.Mock(side_effect=AssertionError("observation signalled"))
    monkeypatch.setattr(cgroups, "terminate", signal)
    monkeypatch.setattr(cgroups, "is_populated", lambda _path: False)
    assert (
        Scopes(groups.running, groups.drain_metrics).population("g1")
        is Population.EMPTY
    ), "verified emptiness is reported without escalation"
    signal.assert_not_called()
    assert groups.running == before, "observation preserves the resource registry"
    assert running.kill_at == pytest.approx(0.0), (
        "observation never consumes an armed deadline"
    )
    assert supervisor.admission.tokens_held() == held, "admission retains the token"


def test_population_query_does_not_emit_metrics(
    supervisor: Supervisor, metric_sink: RecordingSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct scope reads leave the metric sink untouched on success or failure."""
    scopes = Scopes(supervisor.groups.running, supervisor.groups.drain_metrics)
    monkeypatch.setattr(cgroups, "is_populated", lambda _path: False)
    assert scopes.population("g1") is Population.EMPTY, (
        "an empty scope has no live work"
    )
    monkeypatch.setattr(cgroups, "is_populated", lambda _path: True)
    assert scopes.population("g1") is Population.POPULATED, (
        "a populated scope retains work"
    )
    with pytest.raises(KeyError):
        scopes.population("missing")

    missing = KeyError("missing")
    registry = mock.MagicMock(spec=dict)
    registry.__getitem__.side_effect = missing
    with pytest.raises(KeyError) as caught_missing:
        Scopes(registry, supervisor.groups.drain_metrics).population("missing")
    assert caught_missing.value is missing, "registry errors propagate unchanged"

    failure = OSError("population unavailable")
    monkeypatch.setattr(cgroups, "is_populated", mock.Mock(side_effect=failure))
    with pytest.raises(OSError, match="population unavailable") as caught:
        scopes.population("g1")
    assert caught.value is failure, "direct reads preserve the original exception"
    assert metric_sink.records == [], "query callers choose their observation policy"


def test_observation_adapter_preserves_error_and_reports_recovery(
    supervisor: Supervisor, metric_sink: RecordingSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The concrete command emits failure and recovery without owning tokens."""
    from buildlimits.group_scope import ObservedScopes

    groups = supervisor.groups
    observation = ObservedScopes(groups.running, groups.drain_metrics)
    failure = OSError("unavailable")
    probe = mock.Mock(side_effect=[failure, False])
    monkeypatch.setattr(cgroups, "is_populated", probe)
    before = dict(groups.running)
    held = supervisor.admission.tokens_held()
    with pytest.raises(OSError, match="unavailable") as caught:
        observation.observe_population("g1")
    assert caught.value is failure, "the concrete adapter preserves the original error"
    assert observation.observe_population("g1") is Population.EMPTY, (
        "the retry observes an empty scope"
    )
    assert [record["BUILD_LIMITS_DRAIN_STATE"] for record in metric_sink.records] == [
        "failed",
        "recovered",
    ], "verified emptiness reports recovery after the failed observation"
    assert probe.call_args_list == [mock.call(before["g1"].scope_dir)] * 2, (
        "both observations probe the same scope"
    )
    assert groups.running == before, "sampling preserves group registration"
    assert supervisor.admission.tokens_held() == held, "sampling cannot release tokens"
