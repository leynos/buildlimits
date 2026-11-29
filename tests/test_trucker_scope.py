"""Unit checks for the real-Trucker scope helpers.

The helpers read procfs and drive systemd, so most of their behaviour is
exercised only by the opt-in host checks. The two decisions here are pure or
easy to isolate: a process state that follows a name containing spaces, and a
teardown that has no compiler record but does know the unit name.
"""

import subprocess

import pytest
import trucker_scope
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


def test_abort_scope_stops_the_unit_when_no_cgroup_was_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup failure before the compiler record still ends the scope."""
    stopped: list[str] = []
    monkeypatch.setattr(trucker_scope, "stop_unit", stopped.append)
    with subprocess.Popen(["/bin/true"]) as process:
        process.wait(timeout=30)
        trucker_scope.abort_scope(process, None, "buildlimits-trucker-test")

    assert stopped == ["buildlimits-trucker-test"], (
        "the unit name is the only identity left before the compiler records"
    )
