"""When the supervisor folds a queue change relative to blocking work.

``token_arrived`` removes the request from the queue and the real registry then
blocks in the systemd call that creates the compiler scope. The depth has to be
folded at that removal, before placement starts; otherwise the open interval
keeps integrating the depth the supervisor has already left behind, and the
published queue mean grows with however long systemd takes.
"""

import types
import typing as typ
from unittest import mock

import pytest
from groups_helpers import FakeGroups
from request_helpers import crate_pending
from supervisor_helpers import one_slot_supervisor

from buildlimits import supervisor_observability
from buildlimits.admission import CachePermission
from buildlimits.metrics_pressure import Publication

if typ.TYPE_CHECKING:
    from buildlimits.groups import Groups


def test_a_blocked_placement_cannot_extend_the_queue_integral() -> None:
    """Depth is folded when a token dequeues a request, before placement runs.

    The request waits ten seconds. Placement then spends five seconds inside
    the scope call, which must not add queue-seconds: only the ten seconds the
    request actually spent waiting may reach the published mean.
    """
    queued_when_placement_blocked: list[int] = []

    with one_slot_supervisor() as scenario:
        supervisor = scenario.supervisor

        def _block_on_the_scope_call() -> None:
            """Model the systemd call a real placement waits for."""
            queued_when_placement_blocked.append(supervisor.admission.counts().queued)
            scenario.clock.time = 15.0

        supervisor.groups = typ.cast(
            "Groups",
            FakeGroups(
                order=[],
                placed=types.SimpleNamespace(exec_error=None),
                on_place=_block_on_the_scope_call,
            ),
        )
        supervisor.requests.pending[1] = crate_pending(1)
        supervisor._apply(supervisor.admission.submit(1, cacheable=False))
        scenario.clock.time = 10.0
        supervisor._apply(
            supervisor.admission.token_arrived(
                b"a", cache_permitted=CachePermission.PERMITTED
            )
        )
        supervisor_observability.publish_final(supervisor)

    gauges = [
        record
        for record in scenario.sink.records
        if record["BUILD_LIMITS_EVENT"] == "gauges"
    ]
    assert queued_when_placement_blocked == [0], (
        "placement starts only after the queue has already changed"
    )
    assert gauges[-1]["BUILD_LIMITS_QUEUED_SECONDS"] == "10.000", (
        "only the ten seconds the request waited count towards the mean"
    )
    assert gauges[-1]["BUILD_LIMITS_INTERVAL_SECONDS"] == "15.000", (
        "the interval still covers the whole placement"
    )
    assert any(
        record["BUILD_LIMITS_EVENT"] == "request_admitted"
        for record in scenario.sink.records
    ), "the scenario must reach a successful placement"


def test_clock_faults_are_bounded_and_do_not_escape(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A broken clock cannot prevent effects or make shutdown fail."""
    with one_slot_supervisor() as scenario:
        supervisor = scenario.supervisor
        supervisor.clock = mock.Mock(side_effect=RuntimeError("private"))
        for _ in range(2):
            supervisor_observability.before_effects(supervisor)
            result = supervisor_observability.publish_final(supervisor)
            assert result is Publication.SUPPRESSED, "the interval did not close"
    lines = capsys.readouterr().err
    assert lines.count("before_effects") == 1, "one warning per failing operation"
    assert lines.count("final_gauges") == 1, "shutdown failure is observable"
    assert "private" not in lines, "diagnostics omit exception details"


def test_forced_publication_failure_is_reported() -> None:
    """A failing sink does not escape the final publication boundary."""
    with one_slot_supervisor() as scenario:
        supervisor = scenario.supervisor
        with mock.patch.object(supervisor.gauges, "publish", side_effect=OSError):
            result = supervisor_observability.publish_final(supervisor)
        assert result is Publication.SUPPRESSED, "publication failure is contained"
        assert scenario.sink.of_event("observation_failure"), "loss is observable"


@pytest.mark.parametrize("operation", ["sample", "publish_due"])
def test_failed_transition_observation_preserves_effects(operation: str) -> None:
    """Sampling and publication cannot consume an already committed effect."""
    with one_slot_supervisor() as scenario:
        supervisor = scenario.supervisor
        effects = supervisor.admission.submit(1)
        committed = supervisor.admission.counts()
        with mock.patch.object(
            supervisor_observability, operation, side_effect=OSError
        ):
            supervisor._apply(effects)
        assert supervisor.admission.counts() == committed, "the ledger is unchanged"
        assert scenario.pool.outstanding == 1, "the grant request still ran"
        assert scenario.sink.of_event("observation_failure"), "failure was counted"


def test_sampler_exception_cannot_be_masked_by_publication() -> None:
    """The inner sampling boundary reports suppression while effects still run."""
    with one_slot_supervisor() as scenario:
        supervisor = scenario.supervisor
        effects = supervisor.admission.submit(1)
        with (
            mock.patch.object(supervisor.gauges, "sample", side_effect=OSError),
            mock.patch.object(
                supervisor.gauges, "publish", wraps=supervisor.gauges.publish
            ) as publish,
        ):
            result = supervisor_observability.before_effects(supervisor)
            supervisor._apply(effects)
        assert result is Publication.SUPPRESSED, "the failed sample decides the result"
        publish.assert_not_called()
        assert scenario.pool.outstanding == 1, "the request still reaches the pool"
        failures = scenario.sink.of_event("observation_failure")
        assert len(failures) == 2, "one diagnostic per sampling attempt"
        assert all(
            record["BUILD_LIMITS_OPERATION"] == "gauge_sample" for record in failures
        ), "the sample fault is distinguished from a publication fault"
