"""Check the PoolPort lifecycle for LocalPool and TokenPool with Admission."""

import contextlib
import errno
import os
import typing as typ
from pathlib import Path
from types import SimpleNamespace

import pytest
from pool_helpers import collect_grant

from buildlimits import supervisor_polling
from buildlimits.admission import Admission, CachePermission
from buildlimits.effects import Launch, RequestToken, ReturnToken, Shutdown
from buildlimits.local_pool import LocalPool
from buildlimits.pool import TokenPool

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.pool_port import PoolPort
    from buildlimits.supervisor import Supervisor


@pytest.fixture(params=["local", "guildmaster"])
def pool(request: pytest.FixtureRequest, tmp_path: Path) -> cabc.Iterator[PoolPort]:
    """Provide one slot without accessing a host device.

    Yields
    ------
    PoolPort
        A local pool or a single-reader FIFO-backed device adapter.
    """
    if request.param == "local":
        selected = LocalPool(1)
    else:
        device = tmp_path / "pool"
        os.mkfifo(device)
        selected = TokenPool(device)
        selected.give_back(b"+")
    with contextlib.closing(selected):
        yield selected


def _request_grant(pool: PoolPort) -> Admission:
    """Start a read only after the admission ledger asks for capacity.

    Returns
    -------
    Admission
        A ledger with a single outstanding token request.
    """
    admission = Admission()
    effects = admission.submit(1)
    assert RequestToken() in effects, "a queued launch needs a grant"
    pool.request()
    return admission


@pytest.mark.parametrize("ending", ["failed_launch", "cancelled_before_delivery"])
def test_grant_reuse_after_unlaunched_request(pool: PoolPort, ending: str) -> None:
    """Every unlaunched grant becomes available to the next independent request."""
    admission = _request_grant(pool)
    if ending == "cancelled_before_delivery":
        admission.cancel(1)
    grant = collect_grant(pool)
    effects = admission.token_arrived(grant, cache_permitted=CachePermission.PERMITTED)
    if ending == "failed_launch":
        assert effects == [Launch(1, "g1", cached=False)], (
            "the grant permits a single launch"
        )
        effects = admission.launch_failed("g1")
    assert [effect for effect in effects if isinstance(effect, ReturnToken)] == [
        ReturnToken(grant)
    ], "return the same grant exactly once"
    pool.give_back(grant)
    pool.request()
    next_grant = collect_grant(pool)
    assert not admission.groups, "no compiler owns the returned grant"
    pool.give_back(next_grant)
    assert pool.budget_is_valid(), "ordinary lifecycle preserves backend readiness"


def test_local_pool_fails_closed_after_close() -> None:
    """Closing a local pool invalidates readiness and prevents fresh grants."""
    selected = LocalPool(1)
    selected.request()
    selected.close()
    assert not selected.budget_is_valid(), "a closed pool cannot report readiness"
    with pytest.raises(OSError, match="closed"):
        selected.request()
    assert not selected.collect_grants(), "closed demand cannot mint capacity"


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (
            FileNotFoundError(errno.ENOENT, "missing device", "/dev/guild"),
            "missing device",
        ),
        (
            PermissionError(errno.EACCES, "permission denied", "/dev/guild"),
            "permission denied",
        ),
    ],
    ids=["missing-device", "permission-denied"],
)
def test_health_boundary_preserves_unobservable_device_cause(
    error: OSError, cause: str
) -> None:
    """The supervisor distinguishes failed identity reads from replacement."""
    reasons: list[str] = []
    metrics: list[tuple[str, dict[str, object]]] = []

    class _UnobservablePool:
        """Return the configured stat failure through the pool port."""

        def budget_is_valid(self) -> bool:
            """Raise the device identity read failure."""
            raise error

    supervisor = SimpleNamespace(
        _next_health_poll=0.0,
        settings=SimpleNamespace(device="/dev/guild"),
        pool=_UnobservablePool(),
        admission=SimpleNamespace(healthy=True),
        emit_metric=lambda event, **fields: metrics.append((event, fields)),
        _unhealthy=reasons.append,
    )

    supervisor_polling._poll_pool(typ.cast("Supervisor", supervisor), 1.0)

    assert len(reasons) == 1, "the read failure makes admission unhealthy once"
    assert cause in reasons[0], "the original filesystem cause reaches the boundary"
    assert "was replaced" not in reasons[0], "I/O failure is not mislabelled"
    assert metrics == [("pool_failure", {"operation": "device"})], (
        "the device read is counted once"
    )


@pytest.mark.parametrize("slots", [0, -1])
def test_local_pool_refuses_empty_capacity(slots: int) -> None:
    """Invalid capacity fails at construction before any pool is ready."""
    with pytest.raises(ValueError, match="positive"):
        LocalPool(slots)


@pytest.mark.parametrize("ending", ["shutdown", "health_failure"])
def test_held_grant_drains_before_backend_closes(pool: PoolPort, ending: str) -> None:
    """Both pools retain work until verified emptiness authorizes its return."""
    admission = _request_grant(pool)
    grant = collect_grant(pool)
    admission.token_arrived(grant, cache_permitted=CachePermission.PERMITTED)
    effects = (
        admission.begin_closing() if ending == "shutdown" else admission.health_failed()
    )
    assert not any(isinstance(effect, ReturnToken) for effect in effects), (
        "neither shutdown nor fault can return an occupied grant"
    )
    assert pool.budget_is_valid(), "the owned budget stays ready during drain"
    effects = admission.group_emptied("g1")
    returns = [effect.token for effect in effects if isinstance(effect, ReturnToken)]
    assert returns == [grant], "verified emptiness returns exactly its owned grant"
    pool.give_back(grant)
    assert Shutdown() in effects, "the drained supervisor can now exit"
    assert not admission.groups, "shutdown has no remaining group ownership"
    pool.close()
    assert not pool.budget_is_valid(), "a closed backend cannot report readiness"
    pool.close()
