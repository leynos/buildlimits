"""Fault-kind transitions and the zero-root proof on the server watch.

:mod:`test_server_watch` covers what each fault kind reports in isolation.
This module is the seam between kinds — one watch seeing a live-work fault
and then a manager fault — and the structured root count the automatic
recovery trigger corroborates its starvation proof with. A sibling module
keeps both under the repository's module-size ceiling.
"""

import functools
import typing as typ
from pathlib import Path

from admission_drain_helpers import (
    release_after_settle,
    watch_recovery_action,
    watch_recovery_action_is_fallback,
)
from test_ports import FakeRunner
from test_server_watch import FakeServer, _draining, _watch

from buildlimits import drain_status, sccache_cgroup
from buildlimits.proc_trees import count_children
from buildlimits.sccache import LiveCacheWorkError, ManagedSccache, SccacheError
from buildlimits.server_watch import ServerWatch
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    import pytest

    from buildlimits.cache_backend import CacheBackend, DetachedCacheBackend


# A fault whose root count was never established, so nothing may act on it.
_UNKNOWN_ROOTS = LiveCacheWorkError(
    "live sccache service may retain detached requests; "
    "visible compiler roots=unknown; operator accounting required",
    roots=None,
)
_ZERO_ROOTS = LiveCacheWorkError(
    "live sccache service may retain detached requests; "
    "visible compiler roots=0; operator accounting required",
    roots=0,
)
_POSITIVE_ROOTS = LiveCacheWorkError(
    "live sccache service may retain detached requests; "
    "visible compiler roots=2; operator accounting required",
    roots=2,
)


def _spend_the_fault_budget(watch: ServerWatch) -> None:
    """Exhaust the retry limit, which is when a recovery action is installed."""
    for _ in range(8):
        watch.release_drained_tokens()


def test_a_changed_fault_kind_replaces_the_recovery_action(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Guidance tracks the fault, in both directions and without piling up.

    A stale action is worse than none: it tells the operator to run a command
    that will refuse, while the fault that would actually be cured goes
    unmentioned. Repeated observations of one kind must still log only once.
    """
    now = [0.0]
    server = FakeServer(load=_ZERO_ROOTS)
    watch = _watch(server, _draining(b"a"))
    watch.clock = lambda: now[0]
    _spend_the_fault_budget(watch)
    live_action = watch_recovery_action(watch)
    assert live_action is not None, "the live-work fault installs its guidance"
    capsys.readouterr()

    # One more observation of the same kind neither logs nor rewrites.
    now[0] = 30.0
    watch.release_drained_tokens()
    assert watch_recovery_action(watch) == live_action, "the same kind keeps its action"
    assert not capsys.readouterr().err, "a repeated observation is not re-logged"

    # The cause changes to a manager transport fault.
    now[0] = 60.0
    server.load = SccacheError("injected transport refusal")
    watch.release_drained_tokens()
    manager_action = watch_recovery_action(watch)
    assert manager_action is not None, "the manager fault installs its own guidance"
    assert manager_action != live_action, "stale live-work guidance is replaced"
    assert "build-limits-recover" not in manager_action, (
        "manager guidance names the transport, not the recovery command"
    )
    assert "drain requires operator action" in capsys.readouterr().err, (
        "the replacement guidance is announced"
    )

    # And back again: the kind that returns must replace the manager guidance.
    now[0] = 90.0
    server.load = _ZERO_ROOTS
    watch.release_drained_tokens()
    assert watch_recovery_action(watch) == live_action, (
        "returning to live work restores live-work guidance"
    )
    assert "drain requires operator action" in capsys.readouterr().err, (
        "the restored guidance is announced as a change"
    )


def test_only_a_proven_zero_root_count_answers_the_trigger() -> None:
    """The zero-root proof is true for an established zero and nothing else."""
    for error, expected in [
        (_ZERO_ROOTS, True),
        (_POSITIVE_ROOTS, False),
        (_UNKNOWN_ROOTS, False),
        (SccacheError("injected transport refusal"), False),
    ]:
        watch = _watch(FakeServer(load=error), _draining(b"a"))
        watch.release_drained_tokens()
        assert drain_status.zero_visible_roots(watch.drain) is expected, (
            f"{error!r} must answer {expected}"
        )


def test_only_an_established_positive_count_shows_visible_roots() -> None:
    """Visible roots are true for an established positive count and nothing else.

    An unknown count is neither the zero proof nor visible roots, so the
    recovery deadline can never be started by a reading that saw nothing.
    """
    for error, expected in [
        (_ZERO_ROOTS, False),
        (_POSITIVE_ROOTS, True),
        (_UNKNOWN_ROOTS, False),
        (SccacheError("injected transport refusal"), False),
    ]:
        watch = _watch(FakeServer(load=error), _draining(b"a"))
        watch.release_drained_tokens()
        assert drain_status.roots_are_visible(watch.drain) is expected, (
            f"{error!r} must answer {expected}"
        )


def test_a_cleared_fault_clears_the_root_proof() -> None:
    """The proof cannot outlive the fault whose reading produced it."""
    server = FakeServer(load=_ZERO_ROOTS, stopped=True)
    watch = _watch(server, _draining(b"a"))
    watch.release_drained_tokens()
    assert drain_status.zero_visible_roots(watch.drain) is True, (
        "the fault established the proof"
    )

    server.load = 0
    watch.release_drained_tokens()
    assert watch_recovery_action(watch) is None, "the success cleared the fault"
    assert drain_status.zero_visible_roots(watch.drain) is False, (
        "a cleared fault leaves no root proof behind"
    )


def test_a_readable_live_retention_names_the_operator_command() -> None:
    """A live retention with no pending recovery keeps the mandatory guidance."""
    watch = _watch(FakeServer(load=1), _draining(b"a"))
    watch.release_drained_tokens()
    assert "build-limits-recover" in (watch_recovery_action(watch) or ""), (
        "with no automatic recovery pending, the operator command is named"
    )


def test_a_readable_live_retention_is_a_fallback_while_recovery_pends() -> None:
    """The same retention reads as a fallback while the trigger will act."""
    server = FakeServer(load=1)
    watch = ServerWatch(
        typ.cast("DetachedCacheBackend", server),
        _draining(b"a"),
        "sccache",
        typ.cast("CacheBackend", server),
        automatic_recovery_pending=lambda: True,
    )
    watch.release_drained_tokens()
    assert watch_recovery_action_is_fallback(watch), (
        "the supervisor will recover itself"
    )
    assert "pending" in (watch_recovery_action(watch) or ""), (
        "the guidance says to wait"
    )


def _procfs(root: Path, stat_texts: dict[int, str]) -> None:
    """Stage the ``/proc/<pid>/stat`` files a fixture process tree needs."""
    for pid, stat_text in stat_texts.items():
        entry = root / str(pid)
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "stat").write_text(stat_text, encoding="utf-8")


def _scripted_live_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    procs: str,
    stats: dict[int, str],
) -> ManagedSccache:
    """Script a live snapshot whose cgroup and process tree are fixtures.

    The diagnostic's real counter still runs — the cgroup read, the parentage
    walk and the count — but both of its roots move into the fixture, so the
    test never reads the host's own process table.
    """
    (tmp_path / "cgroup.procs").write_text(procs, encoding="ascii")
    proc = tmp_path / "proc"
    _procfs(proc, stats)
    monkeypatch.setattr(sccache_cgroup.cgroups, "directory", lambda _path: tmp_path)
    wired = functools.partial(count_children, proc=proc)
    text = "MainPID=4242\nControlGroup=/fixture.service\nActiveState=active\n"
    return ManagedSccache(
        "fixture.service",
        Path("/fixture/socket"),
        UserManager(FakeRunner(stdout=text)),
        root_counter=wired,
    )


def test_the_real_cgroup_reader_releases_an_idle_live_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live fixture cache with no compiler child covers no retained work.

    The scripted faults above pin the classification; here the real reader
    runs, so a change that stopped counting roots or that failed to release
    when none are visible fails here rather than only in the fake.
    """
    # The server is the only member, so it has no children to count.
    server = _scripted_live_cache(
        tmp_path,
        monkeypatch,
        procs="4242\n",
        stats={4242: "4242 (sccache) S 1 4242 4242 0 -1"},
    )
    watch = ServerWatch(server, _draining(b"a"), "sccache", server)

    assert release_after_settle(watch), "the real reader found no work to cover"
    assert watch.drain_fault_kind is None, "an idle live cache is no fault"
    assert watch.admission.tokens_held() == 0, "the token returns"


def test_the_real_reader_retains_for_a_visible_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same path keeps the token when the server has a compiler child.

    A guard against the reader always answering zero: with one compiler child
    in the fixture tree, the count must be one, the token must stay held, and
    the zero-root proof must be withheld. The child's parent field is what
    places it in the server's tree.
    """
    server = _scripted_live_cache(
        tmp_path,
        monkeypatch,
        procs="4242\n4243\n",
        stats={
            4242: "4242 (sccache) S 1 4242 4242 0 -1",
            4243: "4243 (rustc) S 4242 42 42 0 -1",
        },
    )
    watch = ServerWatch(server, _draining(b"a"), "sccache", server)

    watch.release_drained_tokens()

    assert watch.drain_fault_kind == "live_work", "the fault kind is still live work"
    assert drain_status.zero_visible_roots(watch.drain) is False, (
        "a visible compiler child withdraws the zero-root proof"
    )
    assert drain_status.roots_are_visible(watch.drain) is True, (
        "the real reader's count reaches the trigger's positive proof"
    )
    assert watch.admission.tokens_held() == 1, "the visible work keeps the token"


def test_a_pending_automatic_recovery_makes_the_command_a_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The guidance follows whether the supervisor will recover by itself."""
    pending = [True]
    now = [0.0]
    server = FakeServer(load=_ZERO_ROOTS)
    watch = ServerWatch(
        typ.cast("DetachedCacheBackend", server),
        _draining(b"a"),
        "sccache",
        typ.cast("CacheBackend", server),
        automatic_recovery_pending=lambda: pending[0],
    )
    watch.clock = lambda: now[0]
    _spend_the_fault_budget(watch)
    assert watch_recovery_action_is_fallback(watch), "recovery is pending"
    assert "pending" in (watch_recovery_action(watch) or ""), "the text says so"
    journal = capsys.readouterr().err
    assert "drain requires operator action" not in journal, journal
    assert "only a fallback" in journal, journal

    pending[0] = False
    assert not watch_recovery_action_is_fallback(watch), "recovery can no longer happen"
    assert "pending" not in (watch_recovery_action(watch) or ""), "the order is back"
    now[0] = 30.0
    watch.release_drained_tokens()
    assert "drain requires operator action" in capsys.readouterr().err, (
        "the journal gives the mandatory wording once the fallback ends"
    )


def test_a_manager_fault_is_never_a_fallback() -> None:
    """Only a live-work fault can be cured by the automatic recovery."""
    server = FakeServer(load=SccacheError("manager down"))
    watch = ServerWatch(
        typ.cast("DetachedCacheBackend", server),
        _draining(b"a"),
        "sccache",
        typ.cast("CacheBackend", server),
        automatic_recovery_pending=lambda: True,
    )
    _spend_the_fault_budget(watch)
    assert not watch_recovery_action_is_fallback(watch), "the manager must be restored"
    assert "do not stop" in (watch_recovery_action(watch) or ""), "mandatory guidance"
