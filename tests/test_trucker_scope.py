"""Unit checks for the real-Trucker scope helpers.

The helpers read procfs and drive systemd, so most of their behaviour is
exercised only by the opt-in host checks. The two decisions here are pure or
easy to isolate: a process state that follows a name containing spaces, and a
teardown that has no compiler record but does know the unit name.
"""

import subprocess

import pytest
import trucker_scope
from trucker_host import _cargo_release
from trucker_scope import state_from_stat


@pytest.mark.parametrize(
    ("stat", "state"),
    [
        ("123 (slow rustc) Z 1 2 3", "Z"),
        ("123 (slow rustc) R 1 2 3", "R"),
        ("123 (a)b) S 1 2 3", "S"),
        ("not a stat line", ""),
    ],
    ids=["space-in-name", "running", "close-paren-in-name", "malformed"],
)
def test_state_follows_the_last_closing_parenthesis(stat: str, state: str) -> None:
    """A process name with spaces or ``)`` must not shift the state field."""
    assert state_from_stat(stat) == state, f"{stat!r} parsed as {state!r}"


@pytest.mark.parametrize(
    ("text", "release"),
    [
        ("cargo 1.100.0 (abc 2026-01-01)\n", (1, 100)),
        ("cargo 1.99.0 (abc 2025-01-01)\n", (1, 99)),
        ("cargo 1.100.0-nightly (abc 2026-01-01)\n", (1, 100)),
        ("not a version\n", None),
        ("", None),
    ],
    ids=["stable", "old", "nightly", "not-a-version", "empty"],
)
def test_cargo_release_parses_the_version_line(
    text: str, release: tuple[int, int] | None
) -> None:
    """Cargo's version is validated before the pinned checks run."""
    assert _cargo_release(text) == release, f"{text!r} parsed as {release!r}"


@pytest.mark.parametrize(
    ("cgroup", "terminate_fails"),
    [(None, False), ("0::/scope", True)],
    ids=["no-record", "unreadable-cgroup"],
)
def test_abort_scope_falls_back_to_the_unit_name(
    monkeypatch: pytest.MonkeyPatch,
    cgroup: str | None,
    terminate_fails: bool,
) -> None:
    """The unit name still ends the scope when the cgroup cannot."""
    stopped: list[str] = []
    terminated: list[str] = []

    def terminate(path: str) -> None:
        """Record the attempted cgroup and fail when the case asks."""
        terminated.append(path)
        if terminate_fails:
            raise OSError(path)

    monkeypatch.setattr(trucker_scope, "terminate_scope", terminate)
    monkeypatch.setattr(trucker_scope, "stop_unit", stopped.append)
    with subprocess.Popen(["/bin/true"]) as process:
        process.wait(timeout=30)
        trucker_scope.abort_scope(process, cgroup, "buildlimits-trucker-test")

    assert stopped == ["buildlimits-trucker-test"], (
        "the unit name is the fallback when no cgroup can stop the scope"
    )
    assert terminated == ([] if cgroup is None else [cgroup]), (
        "a recorded cgroup is attempted before the unit fallback"
    )
