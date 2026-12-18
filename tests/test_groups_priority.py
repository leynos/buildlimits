"""Each launch failure a group's lifecycle reports is an error-priority line."""

import os
import selectors
import typing as typ
from pathlib import Path

import pytest
from groups_helpers import refuse_fork
from priority_capture import capture_lines
from test_groups import _BrokenManager, _entry, _placing_groups

from buildlimits import group_exec
from buildlimits import groups as groups_module
from buildlimits import launch
from buildlimits.groups import Groups, Running
from buildlimits.journal_priority import Priority
from buildlimits.launch import HeldChild
from buildlimits.systemd import SystemdError


class _Child:
    """A held child whose abandonment reports a reason and whose release fails."""

    pid = 4242
    errors = None

    @staticmethod
    def abandon() -> str | None:
        """Report why the launch was abandoned."""
        return "exec failed"

    @staticmethod
    def release() -> None:
        """Fail as a barrier write does when the pipe has gone."""
        raise OSError(32, "Broken pipe")


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Priority]]:
    """Collect each line the registry writes with its priority."""
    return capture_lines(monkeypatch, groups_module, group_exec)


def _assert_one_error(written: list[tuple[str, Priority]]) -> None:
    """Check that exactly one line was written, at error priority."""
    assert [priority for _, priority in written] == [Priority.ERR], written


def _running_group(selector: selectors.BaseSelector) -> tuple[Groups, Running]:
    """Register a held child whose launch can only fail."""
    groups = _placing_groups(selector, object())
    running = Running("g1", 1, Path("/scope"), typ.cast("HeldChild", _Child()))
    groups.running["g1"] = running
    return groups, running


def test_a_child_that_cannot_start_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    written: list[tuple[str, Priority]],
) -> None:
    """Resource exhaustion at fork is written at error priority."""
    monkeypatch.setattr(launch, "spawn_held", refuse_fork)
    _placing_groups(selector, object()).place(
        _entry(cacheable=False), "g1", cached=False
    )
    _assert_one_error(written)


def test_a_scope_that_cannot_be_made_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    written: list[tuple[str, Priority]],
) -> None:
    """A child that cannot be placed in its scope is written at error priority."""
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: _Child())
    manager = _BrokenManager(SystemdError("cannot create the scope"))
    _placing_groups(selector, manager).place(
        _entry(cacheable=False), "g1", cached=False
    )
    _assert_one_error(written)


def test_an_abandoned_held_child_is_an_error(
    selector: selectors.BaseSelector, written: list[tuple[str, Priority]]
) -> None:
    """A held child abandoned after a failed launch reports at error priority."""
    groups, running = _running_group(selector)
    groups.abandon_held(running)
    _assert_one_error(written)


def test_a_failed_release_is_an_error(
    selector: selectors.BaseSelector, written: list[tuple[str, Priority]]
) -> None:
    """A barrier release that fails is written at error priority."""
    groups, running = _running_group(selector)
    assert not groups.release(running), "the failed release is reported"
    _assert_one_error(written)
    assert "launch release failed" in written[0][0], written


def test_a_compiler_that_cannot_start_is_an_error(
    selector: selectors.BaseSelector, written: list[tuple[str, Priority]]
) -> None:
    """A released child that reports an exec failure is written at error priority."""
    groups = _placing_groups(selector, object())
    read, write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    child = HeldChild(0, None, read)
    groups.running["g1"] = Running("g1", 1, Path("/scope"), child)
    selector.register(read, selectors.EVENT_READ, ("errors", "g1"))
    try:
        os.write(write, b"stage=exec")
        os.close(write)
        write = -1
        assert groups.exec_outcome("g1") == (1, "stage=exec"), "the failure is read"
        _assert_one_error(written)
        assert "stage=exec" in written[0][0], written
    finally:
        if write >= 0:
            os.close(write)
        child.close()
