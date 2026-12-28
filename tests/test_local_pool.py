"""Exercise LocalPool conservation and the supervisor's migration defaults."""

import contextlib
import os
import select
import typing as typ
from pathlib import Path

import pytest
from descriptor_helpers import open_fds, still_open
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import config
from buildlimits.admission import Admission, CachePermission
from buildlimits.effects import Launch, ReturnToken
from buildlimits.local_pool import LocalPool
from buildlimits.pool import Token, TokenPool
from buildlimits.pool_port import PoolFailure

if typ.TYPE_CHECKING:
    from buildlimits.pool_port import PoolPort


@given(st.integers(1, 16), st.lists(st.booleans(), max_size=100))
def test_local_pool_conserves_capacity(slots: int, choices: list[bool]) -> None:
    """Every return restores one slot, including when demand is pending."""
    with contextlib.closing(LocalPool(slots)) as pool:
        held: set[bytes] = set()
        pending = False
        for request in choices:
            if request and not pending:
                pool.request()
                pending = True
            elif held:
                token = held.pop()
                pool.give_back(token)
                with pytest.raises(OSError, match="unknown"):
                    pool.give_back(token)
            ready = select.select([pool.wake_fd], [], [], 0)[0]
            assert bool(ready) == (pending and len(held) < slots), (
                "wake reflects remaining demand and capacity"
            )
            if ready:
                (grant,) = pool.collect_grants()
                assert isinstance(grant, Token), "healthy pool grants a token"
                assert grant.value not in held, "grant identities are unique"
                held.add(grant.value)
                pending = False


def test_backend_migration() -> None:
    """Old configuration files keep their shared budget."""
    assert config.load(None).pool_backend == "local", "no file starts locally"
    assert config.from_mapping({"slots": 4}).pool_backend == "guildmaster", (
        "legacy files keep shared admission"
    )
    with pytest.raises(config.ConfigError, match="pool_backend"):
        config.validate(config.from_mapping({"pool_backend": "other"}))


@pytest.mark.parametrize("permitted", [True, False])
def test_replay_grant(permitted: bool) -> None:
    """The same explicit observation always yields the same composition."""
    for _ in range(2):
        admission = Admission(cached=True)
        admission.submit(1)
        effects = admission.token_arrived(
            b"opaque", cache_permitted=CachePermission.observed(allowed=permitted)
        )
        assert effects == [Launch(1, "g1", cached=permitted)], (
            "permission alone controls composition"
        )
        assert ReturnToken(b"opaque") in admission.launch_failed("g1"), (
            "failed launch returns its grant"
        )


@pytest.mark.parametrize("backend", ["local", "guildmaster"])
def test_pending_grant_survives_cancellation(backend: str, tmp_path: Path) -> None:
    """The pending grant is returned even if the request has disappeared."""
    device = tmp_path / "pool"
    pool: PoolPort
    if backend == "local":
        pool = LocalPool(1)
    else:
        os.mkfifo(device)
        pool = TokenPool(device)
        pool.give_back(b"+")
    with contextlib.closing(pool):
        admission = Admission()
        admission.submit(1)
        pool.request()
        first = _grant(pool)
        admission.token_arrived(first, cache_permitted=CachePermission.PERMITTED)
        admission.submit(2)
        pool.request()
        assert not select.select([pool.wake_fd], [], [], 0)[0], (
            "a second grant waits at capacity"
        )
        admission.cancel(2)
        assert ReturnToken(first) in admission.launch_failed("g1"), (
            "the first grant is conserved"
        )
        pool.give_back(first)
        late = _grant(pool)
        assert admission.token_arrived(
            late, cache_permitted=CachePermission.PERMITTED
        ) == [ReturnToken(late)], "late delivery returns exactly once"
        pool.give_back(late)
        assert pool.budget_is_valid(), "pool identity is stable"
    pool.close()


def _grant(pool: PoolPort) -> bytes:
    """Wait for a grant on either backend, failing on a read fault."""
    assert select.select([pool.wake_fd], [], [], 5)[0], "the selector wakes on delivery"
    (event,) = pool.collect_grants()
    assert isinstance(event, Token), "delivery succeeded"
    return event.value


def test_permission_observation_is_required() -> None:
    """An omitted observation must never silently enable caching."""
    with pytest.raises(TypeError, match="cache_permitted"):
        Admission().token_arrived(b"grant")  # ty: ignore[missing-argument] - exercise the runtime contract.


def test_local_identity_is_injected() -> None:
    """The adapter returns the identity supplied by its configured source."""
    with contextlib.closing(LocalPool(1, grant_identity=lambda: b"chosen")) as pool:
        pool.request()
        grant = _grant(pool)
        assert grant.endswith(b"chosen"), "identity comes from the source"
        pool.give_back(grant)


def test_collecting_without_demand_does_not_mint_a_grant() -> None:
    """An unsolicited collection neither wakes nor asks for an identity."""
    identities: list[bytes] = []

    def next_identity() -> bytes:
        """Record each requested identity and return a stable value."""
        identities.append(b"grant")
        return identities[-1]

    with contextlib.closing(LocalPool(1, grant_identity=next_identity)) as pool:
        assert not select.select([pool.wake_fd], [], [], 0)[0], (
            "no demand means the public wake descriptor stays quiet"
        )
        assert pool.collect_grants() == [], "no demand means no grant event"
        assert not identities, "the identity source is not called"
        assert not select.select([pool.wake_fd], [], [], 0)[0], (
            "collection without demand leaves the wake descriptor quiet"
        )


def test_close_releases_both_pool_descriptors() -> None:
    """Closing a local pool releases its wake pipe's read and write ends."""
    baseline = open_fds()
    pool = LocalPool(1)
    try:
        acquired = open_fds() - baseline
        assert len(acquired) == 2, "the pool owns exactly two pipe descriptors"
        assert pool.wake_fd in acquired, "the public wake descriptor is pool-owned"
        writer_fds = acquired - {pool.wake_fd}
        assert len(writer_fds) == 1, "the other pipe descriptor is the writer"
        (writer_fd,) = tuple(writer_fds)
        descriptors = [pool.wake_fd, writer_fd]
        assert still_open(descriptors) == descriptors, "both ends are open before close"

        pool.close()

        assert not still_open(descriptors), "close releases both pipe descriptors"
    finally:
        pool.close()


def test_close_rejects_a_grant_held_before_close() -> None:
    """A returned grant cannot release local capacity after pool shutdown."""
    with contextlib.closing(LocalPool(1)) as pool:
        pool.request()
        held = _grant(pool)
        pool.close()

        with pytest.raises(OSError, match="unknown"):
            pool.give_back(held)


def test_local_configuration_rejects_a_shared_device() -> None:
    """An explicit device cannot silently become an isolated budget."""
    with pytest.raises(config.ConfigError, match="device requires"):
        config.from_mapping({"pool_backend": "local", "device": "/dev/guild"})


def test_duplicate_identity_cannot_hide_a_held_grant() -> None:
    """A replay collision fails closed without consuming the original grant."""
    identities = iter([b"a", b"a", b"b"])
    with contextlib.closing(LocalPool(2, grant_identity=identities.__next__)) as pool:
        pool.request()
        original = _grant(pool)
        pool.request()
        (failure,) = pool.collect_grants()
        assert isinstance(failure, PoolFailure), "a duplicate must not launch"
        pool.request()
        later = _grant(pool)
        assert later != original, "the fresh identity can still be issued"
        pool.request()
        assert not pool.collect_grants(), "two grants exhaust the budget"
        pool.give_back(original)
        pool.give_back(later)


def test_stale_return_cannot_release_a_replayed_identity() -> None:
    """A recycled identity still refers to a different delivery generation."""
    with contextlib.closing(LocalPool(1, grant_identity=lambda: b"same")) as pool:
        pool.request()
        stale = _grant(pool)
        pool.give_back(stale)
        pool.request()
        current = _grant(pool)
        with pytest.raises(OSError, match="unknown"):
            pool.give_back(stale)
        pool.request()
        assert not pool.collect_grants(), "the current grant remains held"
        pool.give_back(current)


def test_duplicate_demand_and_capacity_preserve_the_wake() -> None:
    """A full budget stays quiet until its held grant is returned."""
    with contextlib.closing(LocalPool(1)) as pool:
        pool.request()
        with pytest.raises(OSError, match="duplicate demand"):
            pool.request()
        held = _grant(pool)
        pool.request()
        assert not select.select([pool.wake_fd], [], [], 0)[0], (
            "a full budget does not signal a grant that cannot fit"
        )
        assert pool.collect_grants() == [], (
            "capacity blocks delivery while the request is pending"
        )
        assert not select.select([pool.wake_fd], [], [], 0)[0], (
            "a blocked grant leaves no stale wake to consume"
        )
        pool.give_back(held)
        assert select.select([pool.wake_fd], [], [], 0)[0], (
            "returning capacity wakes the pending request"
        )
        available = _grant(pool)
        pool.give_back(available)


def test_stale_wake_is_preserved_at_capacity() -> None:
    """A readable pipe cannot grant extra capacity or lose a pending wake."""
    with contextlib.closing(LocalPool(1)) as pool:
        pool.request()
        held = _grant(pool)
        pool.request()
        # Inject a stale notification through the public pipe on Linux.
        Path(f"/proc/self/fd/{pool.wake_fd}").write_bytes(b"!")
        assert select.select([pool.wake_fd], [], [], 0)[0], "the wake is readable"
        assert not pool.collect_grants(), "the held grant exhausts capacity"
        assert os.read(pool.wake_fd, 1) == b"!", "the stale wake remains unread"
        pool.give_back(held)
        pool.give_back(_grant(pool))
