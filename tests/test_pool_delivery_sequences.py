"""Delivery observations and ordered lifecycle replay across concrete pools."""

import contextlib
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pool_helpers import FakePool, collect_grant

from buildlimits.admission import Admission, CachePermission
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Launch, ReturnToken
from buildlimits.local_pool import LocalPool
from buildlimits.pool import Token, TokenPool
from buildlimits.supervisor import Supervisor
from buildlimits.supervisor_polling import PoolDelivery, deliver


def _delivery(supervisor: Supervisor) -> PoolDelivery:
    """Bind the ports after each test installs its collaborators."""
    return PoolDelivery(
        supervisor.admission,
        supervisor.server,
        supervisor._apply,
        supervisor.emit_metric,
        supervisor._unhealthy,
    )


@pytest.mark.parametrize("permission", [True, False])
def test_delivery_samples_permission_after_request(permission: bool) -> None:
    """The supervisor samples permission after the outstanding read begins."""
    supervisor = Supervisor(SupervisorConfig(), clock=lambda: 0.0)
    with supervisor.selector:
        supervisor.admission = Admission(cached=True)
        with (
            mock.patch.object(
                type(supervisor.server), "cache_allowed", return_value=not permission
            ) as observe,
        ):
            supervisor.pool = FakePool(wake_fd=-1, scripted=[Token(b"grant")])
            supervisor._apply(supervisor.admission.submit(1))
            observe.assert_not_called()
            observe.return_value = permission
            with mock.patch.object(supervisor, "_apply") as apply:
                supervisor._pool_events()
        assert apply.call_args.args[0] == [Launch(1, "g1", cached=permission)], (
            "delivery uses the permission observed after submission"
        )
        observe.assert_called_once()


def test_observer_failure_has_metric_and_safe_journal(metrics, metric_sink) -> None:
    """A failure is diagnosable without including the observer's private message."""
    from buildlimits.supervisor import SupervisorTelemetry

    supervisor = Supervisor(
        SupervisorConfig(),
        clock=lambda: 0.0,
        telemetry=SupervisorTelemetry(metrics=metrics),
    )
    with (
        supervisor.selector,
        mock.patch.object(
            type(supervisor.server),
            "cache_allowed",
            side_effect=ValueError("private-detail"),
        ),
        mock.patch("buildlimits.supervisor.log") as journal,
        mock.patch.object(supervisor, "_apply"),
    ):
        deliver(_delivery(supervisor), b"grant")
    assert any(
        r.get("BUILD_LIMITS_EVENT") == "pool_failure"
        and r.get("BUILD_LIMITS_OPERATION") == "cache_permission"
        for r in metric_sink.records
    ), metric_sink.records
    assert "ValueError" in str(journal.call_args_list), (
        "journal identifies failure class"
    )
    assert "private-detail" not in str(journal.call_args_list), (
        "journal omits private message"
    )


@pytest.mark.parametrize("backend", ["local", "guildmaster"])
@given(
    st.lists(
        st.sampled_from(["cancel", "fail", "stop", "probe", "run"]),
        min_size=1,
        max_size=12,
    )
)
def test_generated_lifecycles_conserve_both_pools(
    backend: str, endings: list[str]
) -> None:
    """Each ordered lifecycle reuses the same budget with no premature returns."""
    with tempfile.TemporaryDirectory() as directory:
        device = Path(directory) / "pool"
        os.mkfifo(device)
        selected = LocalPool(1) if backend == "local" else TokenPool(device)
        if backend == "guildmaster":
            selected.give_back(b"+")
        with contextlib.closing(selected):
            for ending in endings:
                admission = Admission()
                admission.submit(1)
                selected.request()
                match ending:
                    case "cancel":
                        admission.cancel(1)
                    case "stop":
                        admission.begin_closing()
                    case "probe":
                        admission.health_failed()
                token = collect_grant(selected)
                effects = admission.token_arrived(
                    token,
                    cache_permitted=CachePermission.UNOBSERVED
                    if ending == "probe"
                    else CachePermission.PERMITTED,
                )
                if ending in {"run", "fail"}:
                    assert Launch(1, "g1", cached=False) in effects, (
                        "the owner must launch"
                    )
                    assert "g1" in admission.groups, "the launch retains the token"
                    assert not any(isinstance(e, ReturnToken) for e in effects), (
                        "a live group still owns its grant"
                    )
                    effects = (
                        admission.launch_failed("g1")
                        if ending == "fail"
                        else admission.group_emptied("g1")
                    )
                assert [e.token for e in effects if isinstance(e, ReturnToken)] == [
                    token
                ], "settled lifecycle returns exactly the original grant"
                selected.give_back(token)
                assert not admission.groups, "no owner remains after return"


def test_ordered_observations_replay_identically() -> None:
    """Replaying queue, cancellation and permission inputs yields identical effects."""
    traces = []
    for _ in range(2):
        admission = Admission(cached=True)
        trace = [admission.submit(1), admission.submit(2), admission.cancel(1)]
        trace.extend((
            admission.token_arrived(b"first", cache_permitted=CachePermission.DENIED),
            admission.group_emptied("g1"),
            admission.submit(3),
            admission.token_arrived(
                b"second", cache_permitted=CachePermission.PERMITTED
            ),
            admission.health_failed(),
            admission.group_emptied("g2"),
        ))
        traces.append(trace)
    assert traces[0] == traces[1], "identical observed sequence has identical effects"
    assert Launch(2, "g1", cached=False) in traces[0][3], (
        "first observation disables caching"
    )
    assert Launch(3, "g2", cached=True) in traces[0][6], (
        "later observation enables caching"
    )
