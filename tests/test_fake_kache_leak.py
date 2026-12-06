"""The fake-kache leak mode: its marker, lifetime and cleanup.

The wrapper publishes a kache-named child's identifier before it runs the
compiler. These tests check the publication itself, the child's recorded
lifetime, and the cleanup paths: a wrapper that fails after recording, one
whose publication fails, and a stand-in whose executable link is not kache.

The wrapper makes its ``/proc`` observation itself, as the child's parent,
because that is the one vantage point a hosted CI runner does not take away.
Reading a live process from outside is covered by the guard test instead.
The process helpers live in :mod:`fake_kache_leak_support`.
"""

import contextlib
import os
import signal
import sys
from pathlib import Path

import pytest
from fake_kache_leak_support import (
    ended,
    group_pids,
    has_exited,
    leak_environment,
    observe_leak,
    start_leak_wrapper,
    stop_wrapper_group,
)
from fake_kache_module import fake_kache
from harness_processes import wait_for


@pytest.mark.parametrize("compiler_status", [0, 7], ids=["succeeds", "fails"])
def test_the_leak_mode_records_a_child_the_test_removes(
    tmp_path: Path, compiler_status: int
) -> None:
    """The leak produces the evidence the guard reads, and the test can remove it.

    The binary is copied rather than linked, and into a fresh directory, so the
    fixture can present the name the guard matches without ever writing through
    a path that might already be a symlink. It is a copy of ``bash`` held open
    on a FIFO the test owns, not a coreutils applet: where coreutils is a
    multicall binary the renamed applet exits at once, and the marker would
    name a process that had already gone.

    What is asserted is the fixture's own contract: it started a process whose
    executable is named ``kache`` and wrote that process's identifier to the
    marker. The fixture makes the ``/proc`` observation itself, as the child's
    parent, because that is the one vantage point a hosted CI runner does not
    take away -- a grandchild is not reliably observable from a test that only
    started the wrapper, even while the wrapper runs, and a test that reads it
    from there passes locally and fails on every hosted run. The observation
    reaching the test through the wrapper's exit status is deliberate: reading
    the name again from outside would reintroduce exactly the race the fixture
    just removed. Reading a live process is covered instead by
    ``test_kache_guard.test_the_guard_finds_a_real_process_named_kache_that_it_was_shown``,
    which starts and owns the process itself.

    The failing compiler case exercises a wrapper that exits non-zero after
    recording the child; the observation still recovers the identifier and
    removes the child. The wrapper's name check itself is proved by
    ``test_the_leak_mode_rejects_a_child_that_does_not_present_kache``, whose
    child can never satisfy it.
    """
    compiler = [sys.executable, "-c", f"raise SystemExit({compiler_status})"]
    run = observe_leak(tmp_path, compiler)
    assert not run.timed_out, "the wrapper finished within the timeout"
    assert run.status == compiler_status, "the wrapper relays the compiler status"
    assert run.pid > 0, "the marker names the process the wrapper started"


def test_a_wrapper_that_hangs_is_killed_and_its_child_removed(tmp_path: Path) -> None:
    """A wrapper timeout still removes the child the marker records.

    The compiler publishes its own pid and sleeps for an hour, far past both
    the observation's timeout and the assertion's deadline, so it cannot end
    naturally while the test waits. The observation kills the wrapper's
    session, which is what ends the compiler, and the test asserts that exact
    process has ended. The bounded run returns rather than hanging in
    ``Popen.__exit__``, and a compiler that survived broken cleanup is killed
    before the test ends.
    """
    compiler_marker = tmp_path / "compiler.pid"
    script = (
        "import os, pathlib, time; "
        f"marker = pathlib.Path({str(compiler_marker)!r}); "
        "pending = marker.with_suffix('.pending'); "
        "pending.write_text(str(os.getpid()), encoding='ascii'); "
        "pending.replace(marker); "
        "time.sleep(3600)"
    )
    run = observe_leak(
        tmp_path,
        [sys.executable, "-c", script],
        wrapper_timeout=0.2,
        compiler_marker=compiler_marker,
    )
    assert run.timed_out, "the wrapper outlived the observation's timeout"
    assert run.status is None, "a killed wrapper has no exit status"
    assert run.compiler_pid is not None, "the compiler published its identifier"
    compiler_pid = run.compiler_pid
    try:
        assert wait_for(lambda: ended(compiler_pid), timeout=10), (
            "the timeout path ended the compiler"
        )
    finally:
        # A compiler that outlived a broken cleanup must not do so past the test.
        with contextlib.suppress(ProcessLookupError):
            os.kill(compiler_pid, signal.SIGKILL)


def test_publishing_a_marker_exposes_only_complete_content(tmp_path: Path) -> None:
    """A published marker is complete, and no pending file is left behind."""
    marker = tmp_path / "leaked.pid"
    fake_kache.publish_pid(marker, 4242)
    assert marker.read_text(encoding="ascii") == "4242\n", "the marker is complete"
    assert not (tmp_path / "leaked.pid.pending").exists(), "no pending file remains"


def test_publishing_a_marker_uses_atomic_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publication goes through replacement, so a refusal leaves no marker.

    A direct ``write_text`` implementation would create the marker before the
    failure and fail this assertion.
    """
    marker = tmp_path / "leaked.pid"

    def refuse(self: Path, target: str | Path) -> Path:
        """Refuse the replacement the publication depends on."""
        msg = "replace refused"
        raise OSError(msg)

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(OSError, match="replace refused"):
        fake_kache.publish_pid(marker, 4242)
    assert not marker.exists(), "nothing was published"


def test_the_leak_mode_rejects_a_child_that_does_not_present_kache(
    tmp_path: Path,
) -> None:
    """A child whose executable link is not kache is never recorded.

    The stand-in is a script named kache, so its executable link names the
    interpreter rather than the file. The wrapper's name check can therefore
    never pass for it: it times out, exits non-zero, and writes no marker. A
    wrapper that skipped that check would record the child and exit zero.
    """
    marker = tmp_path / "leaked.pid"
    env = leak_environment(tmp_path, marker)
    stand_in = tmp_path / "kache"
    stand_in.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    stand_in.chmod(0o755)
    env["FAKE_KACHE_LEAK_BINARY"] = str(stand_in)
    wrapper = start_leak_wrapper(env, [sys.executable, "-c", "pass"])
    try:
        wrapper.communicate(timeout=30)
    finally:
        stop_wrapper_group(wrapper, None)
    assert wrapper.returncode not in {0, None}, "the wrapper refused the child"
    assert not marker.exists(), "the marker was never written"


def test_a_failed_marker_publication_stops_the_child_and_reaps(
    tmp_path: Path,
) -> None:
    """A publication that fails after the child starts still leaves nothing.

    The marker's parent does not exist, so the fixture fails its publication
    after starting the FIFO-blocked child. The missing-pid cleanup signals the
    wrapper's group, which is the only handle on that child, before reaping
    the wrapper.
    """
    marker = tmp_path / "absent" / "leaked.pid"
    env = leak_environment(tmp_path, marker)
    wrapper = start_leak_wrapper(env, [sys.executable, "-c", "pass"])
    try:
        assert wait_for(
            lambda: bool(group_pids(wrapper.pid) - {wrapper.pid}), timeout=30
        ), "the child joined the wrapper's group"
        assert wait_for(lambda: has_exited(wrapper.pid), timeout=30), (
            "the wrapper failed its publication"
        )
    finally:
        stop_wrapper_group(wrapper, None)
    assert not marker.exists(), "the marker was never published"
    assert wrapper.returncode not in {0, None}, "the wrapper reported the failure"
    assert wait_for(lambda: not group_pids(wrapper.pid), timeout=10), (
        "the group was emptied"
    )
