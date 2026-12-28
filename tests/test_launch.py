"""Tests for forking, holding and releasing launch children."""

import dataclasses as dc
import json
import os
import select
import signal
import sys
import time
import typing as typ
from pathlib import Path
from types import SimpleNamespace

import launch_helpers
import pytest
from launch_helpers import plan, wait_reaped

from buildlimits import launch
from buildlimits.attributes import (
    AttributePlan,
    ProcessAttributes,
    capture,
    plan_attributes,
)


def _env() -> dict[str, str]:
    """Provide a minimal environment so a shell can find its builtins."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


def _spec(argv: tuple[str, ...], cwd: Path) -> launch.LaunchSpec:
    """Build a launch spec with no descriptors to relocate."""
    return launch.LaunchSpec(
        argv=argv,
        env=_env(),
        cwd=str(cwd),
        received_fds=(),
        fd_targets=(),
        plan=plan(umask=0o22),
    )


def _launch_and_capture_attributes(
    tmp_path: Path, attribute_plan: AttributePlan
) -> dict[str, object]:
    """Launch a child that reports its observed process attributes."""
    report = tmp_path / "attributes.json"
    script = (
        "import dataclasses, json; from pathlib import Path; "
        "from buildlimits.attributes import capture; "
        f"Path({str(report)!r}).write_text(json.dumps(dataclasses.asdict(capture())))"
    )
    spec = dc.replace(
        _spec((sys.executable, "-c", script), tmp_path), plan=attribute_plan
    )
    child = launch.spawn_held(spec)
    try:
        child.release()
        code, signal_number = launch.exit_of(_await_exec(child))
        assert (code, signal_number) == (0, None), "child applied its launch plan"
        return typ.cast("dict[str, object]", json.loads(report.read_text()))
    finally:
        if child.reaped:
            child.close()
        else:
            child.abandon()


def _open_fds() -> set[int]:
    """List this process's open descriptor numbers."""
    return {int(entry.name) for entry in Path("/proc/self/fd").iterdir()}


# ``select`` returns the moment the child writes or exits, so the bound only
# names a child that never runs. A forked child must be scheduled before it can
# exec, and on a loaded host that took longer than the one second this had.
_CHILD_WAIT_SECONDS = 20.0
_PYTEST_TIMEOUT_SECONDS = 30.0  # mirrors ``timeout`` in pyproject.toml
_MINIMUM_CHILD_NOFILE = 16


def _wait_readable(fd: int | None, timeout: float = _CHILD_WAIT_SECONDS) -> None:
    """Block until a descriptor is readable, or fail the test."""
    assert fd is not None, "the child still has its error pipe"
    ready, _, _ = select.select([fd], [], [], timeout)
    assert ready, f"descriptor {fd} did not become readable within {timeout}s"


def _await_exec(child: launch.HeldChild) -> int:
    """Wait for the exec outcome, then the reap, within one shared allowance."""
    deadline = time.monotonic() + _CHILD_WAIT_SECONDS
    _wait_readable(child.errors, max(0.0, deadline - time.monotonic()))
    return wait_reaped(child, max(0.0, deadline - time.monotonic()))


def test_spawn_held_blocks_the_child_until_release(tmp_path: Path) -> None:
    """A held child must not run its compiler before release."""
    marker = tmp_path / "marker"
    spec = _spec(("/bin/sh", "-c", f"touch {marker}"), tmp_path)
    child = launch.spawn_held(spec)
    try:
        assert not marker.exists(), "the compiler has not run before release"
        child.release()
        wait_reaped(child)
        assert marker.exists(), "the compiler ran once released"
    finally:
        child.close()


@pytest.mark.parametrize(
    ("program", "expected_code"), [("/bin/true", 0), ("/bin/false", 1)]
)
def test_release_then_reap_returns_the_compilers_exit(
    tmp_path: Path, program: str, expected_code: int
) -> None:
    """Releasing a held child lets it run; reaping yields its real exit code."""
    spec = _spec((program,), tmp_path)
    child = launch.spawn_held(spec)
    try:
        child.release()
        status = wait_reaped(child)
        code, signal_number = launch.exit_of(status)
        assert code == expected_code, f"the compiler exits with code {expected_code}"
        assert signal_number is None, "a normal exit carries no signal"
    finally:
        child.close()


def test_exec_failure_is_reported(tmp_path: Path) -> None:
    """A nonexistent program fails exec and the error pipe reports it."""
    missing = tmp_path / "does-not-exist"
    spec = _spec((str(missing),), tmp_path)
    child = launch.spawn_held(spec)
    try:
        child.release()
        status = _await_exec(child)
        message = launch.read_exec_outcome(child)
        assert message is not None, "a failed exec reports a message"
        assert missing.name in message, "the message names the missing program"
        assert "stage=exec" in message, "the failing stage is explicit"
        code, signal_number = launch.exit_of(status)
        assert code == launch.EXEC_FAILURE_STATUS, (
            "the child exits with the exec-failure status"
        )
        assert signal_number is None, "the child was not signalled"
    finally:
        child.close()


def test_read_exec_outcome_is_none_after_successful_exec(tmp_path: Path) -> None:
    """A compiler that starts closes the error pipe without writing to it."""
    spec = _spec(("/bin/true",), tmp_path)
    child = launch.spawn_held(spec)
    try:
        child.release()
        _await_exec(child)
        assert launch.read_exec_outcome(child) is None, (
            "a started compiler reports no failure"
        )
    finally:
        child.close()


def test_read_exec_outcome_returns_none_without_an_error_pipe() -> None:
    """Reading with no error pipe reports that the compiler started."""
    child = launch.HeldChild(pid=0, barrier=None, errors=None)
    assert launch.read_exec_outcome(child) is None, "no error pipe means no failure"


def test_read_exec_outcome_reassembles_chunked_writes(tmp_path: Path) -> None:
    """A message longer than one read is returned whole and in order."""
    # A regular file holds the whole payload without depending on pipe capacity.
    payload = b"x" * 5000 + b"y" * 5000  # more than one 4096-byte read
    source = tmp_path / "errors"
    source.write_bytes(payload)
    original = os.open(source, os.O_RDONLY | os.O_CLOEXEC)
    owned = os.dup(original)
    child = launch.HeldChild(pid=0, barrier=None, errors=owned)
    try:
        os.lseek(owned, 0, os.SEEK_SET)
        message = launch.read_exec_outcome(child)
        assert message == payload.decode("utf-8"), "the reads are joined in order"
        assert child.errors is None, "the error descriptor is forgotten"
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(owned)
    finally:
        if child.errors is not None:
            os.close(child.errors)
        os.close(original)


def test_abandon_kills_and_reaps_without_running_the_compiler(tmp_path: Path) -> None:
    """An abandoned child never executes its compiler, and leaves nothing open."""
    marker = tmp_path / "marker"
    spec = _spec(("/bin/sh", "-c", f"touch {marker}"), tmp_path)
    child = launch.spawn_held(spec)
    barrier_fd, errors_fd = child.barrier, child.errors
    open_before = _open_fds()
    assert {barrier_fd, errors_fd} <= open_before, "the held child's pipes are open"
    child.abandon()
    open_after = _open_fds()
    assert child.reaped, "the abandoned child is reaped"
    assert child.barrier is None, "the barrier descriptor is forgotten"
    assert child.errors is None, "the error descriptor is forgotten"
    assert {barrier_fd, errors_fd}.isdisjoint(open_after), (
        "the held child's pipes are closed"
    )
    assert not marker.exists(), "an abandoned child never runs its compiler"


def test_close_closes_remaining_descriptors(tmp_path: Path) -> None:
    """Close releases the supervisor's descriptors once the child has exited."""
    spec = _spec(("/bin/true",), tmp_path)
    child = launch.spawn_held(spec)
    try:
        child.release()
        wait_reaped(child)
        errors_fd = child.errors
        assert errors_fd is not None, "the error pipe is still open before close"
        assert errors_fd in _open_fds(), "the error descriptor is open"
        child.close()
        assert errors_fd not in _open_fds(), "close closes the error descriptor"
    finally:
        if not child.reaped:
            child.abandon()
        child.close()
    assert child.errors is None, "close forgets the descriptor"


# Linux encodes a normal exit as ``code << 8`` and a fatal signal as its number.
@pytest.mark.parametrize("code", [0, 1, 127])
def test_exit_of_decodes_normal_exit_codes(code: int) -> None:
    """A normally exited child decodes to its exit code and no signal."""
    assert launch.exit_of(code << 8) == (code, None), (
        "a normal exit decodes to its code with no signal"
    )


def test_exit_of_decodes_death_by_signal() -> None:
    """A child killed by a signal decodes to that signal with no exit code."""
    assert launch.exit_of(signal.SIGTERM) == (None, signal.SIGTERM), (
        "a signalled child decodes to the signal with no exit code"
    )


def test_the_two_child_waits_stay_inside_the_test_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow start must not leave the reap wait a second full allowance."""
    clock = [0.0]

    def fake_select(
        _r: list[int], _w: list[int], _x: list[int], timeout: float
    ) -> tuple[list[int], list[int], list[int]]:
        """Report the descriptor ready after a fake 19 s slow start."""
        clock[0] += min(timeout, 19.0)  # a slow start that does arrive
        return [7], [], []

    def fake_sleep(seconds: float) -> None:
        """Advance the fake clock instead of sleeping."""
        clock[0] += seconds

    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=fake_sleep)
    monkeypatch.setattr(
        sys.modules[__name__], "select", SimpleNamespace(select=fake_select)
    )
    monkeypatch.setattr(sys.modules[__name__], "time", fake_time)
    monkeypatch.setattr(launch_helpers, "time", fake_time)
    stuck = SimpleNamespace(errors=7, pid=1, reap=lambda: None)
    with pytest.raises(AssertionError, match="was not reaped"):
        _await_exec(typ.cast("launch.HeldChild", stuck))
    assert clock[0] < _PYTEST_TIMEOUT_SECONDS, (
        "both waits together fit inside the per-test timeout"
    )


def test_exec_reproduces_the_complete_captured_attributes(tmp_path: Path) -> None:
    """The real launch path applies every sampled caller attribute before exec."""
    current = capture()
    limits = current.rlimits.copy()
    for name in ("RLIMIT_CORE", "RLIMIT_MEMLOCK"):
        soft, hard = limits[name]
        if soft != 0:
            limits[name] = (0, hard)
            break
    else:
        nofile_soft, nofile_hard = limits["RLIMIT_NOFILE"]
        if nofile_soft <= _MINIMUM_CHILD_NOFILE:
            pytest.skip("no safely reducible process attribute is available")
        limits["RLIMIT_NOFILE"] = (nofile_soft - 1, nofile_hard)
    if current.nice >= 19:
        pytest.skip("the current niceness cannot be increased without privilege")
    caller = dc.replace(
        current,
        umask=current.umask ^ 0o007,
        nice=current.nice + 1,
        rlimits=limits,
    )
    expected = dc.asdict(caller)
    actual = _launch_and_capture_attributes(
        tmp_path, plan_attributes(caller, current.nice, current.rlimits)
    )
    assert actual == json.loads(json.dumps(expected)), (
        "child attributes match the complete plan"
    )


def test_partial_request_applies_supplied_limit_and_inherits_omitted_limit(
    tmp_path: Path,
) -> None:
    """A partial request sets its supplied limit and inherits the supervisor's."""
    current = capture()
    nofile_soft, nofile_hard = current.rlimits["RLIMIT_NOFILE"]
    if nofile_soft <= _MINIMUM_CHILD_NOFILE:
        pytest.skip("RLIMIT_NOFILE is too low to lower safely for a Python child")
    supplied_nofile = nofile_soft - 1
    caller = ProcessAttributes(
        umask=current.umask ^ 0o007,
        nice=current.nice,
        rlimits={"RLIMIT_NOFILE": (supplied_nofile, nofile_hard)},
    )
    attribute_plan = plan_attributes(caller, current.nice, current.rlimits)

    actual = _launch_and_capture_attributes(tmp_path, attribute_plan)
    actual_limits = typ.cast("dict[str, list[int]]", actual["rlimits"])

    assert actual["umask"] == caller.umask, "umask remains independent of niceness"
    assert actual["nice"] == current.nice, "unchanged niceness does not gate launch"
    assert actual_limits["RLIMIT_NOFILE"] == list(
        attribute_plan.rlimits["RLIMIT_NOFILE"]
    ), "the supplied nofile limit is applied"
    assert actual_limits["RLIMIT_FSIZE"] == list(current.rlimits["RLIMIT_FSIZE"]), (
        "an omitted file-size limit inherits the supervisor value"
    )


def test_timed_out_unreleased_child_is_abandoned_and_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout before release abandons and reaps the real launch child."""
    marker = tmp_path / "marker"
    script = f"from pathlib import Path; Path({str(marker)!r}).touch()"
    child = launch.spawn_held(_spec((sys.executable, "-c", script), tmp_path))
    pid = child.pid

    try:
        # Keep the real child behind its barrier while the capture helper
        # exercises its timeout and owns the first attempt at cleanup.
        monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
        monkeypatch.setattr(launch.HeldChild, "release", lambda _self: None)
        monkeypatch.setattr(select, "select", lambda *_args: ([], [], []))
        current = capture()
        with pytest.raises(AssertionError, match="did not become readable"):
            _launch_and_capture_attributes(
                tmp_path, plan_attributes(current, current.nice, current.rlimits)
            )
        assert child.reaped, "timeout cleanup reaps the real child"
        assert child.barrier is None and child.errors is None, (
            "abandonment closes both launch descriptors"
        )
        assert not marker.exists(), "the unreleased child never runs its command"
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if not child.reaped:
            child.abandon()
