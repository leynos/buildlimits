"""Unit checks for the offline Cargo fixture helpers.

The fixture runs Git against a private repository. An inherited repository
location would redirect those commands at the caller's checkout despite
``git -C``, so the fixture clears the variables that can do that.
"""

import typing as typ

from trucker_cargo import _GIT_LOCATION_VARIABLES, _git_environment

if typ.TYPE_CHECKING:
    import pytest


def test_git_environment_drops_repository_location_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's Git location cannot redirect the fixture's commands."""
    for name in _GIT_LOCATION_VARIABLES:
        monkeypatch.setenv(name, "/elsewhere")
    monkeypatch.setenv("TRUCKER_FIXTURE_MARKER", "kept")

    env = _git_environment()

    assert all(name not in env for name in _GIT_LOCATION_VARIABLES), (
        "no repository-location override reaches a fixture git command"
    )
    assert env["TRUCKER_FIXTURE_MARKER"] == "kept", (
        "the rest of the environment is preserved"
    )
