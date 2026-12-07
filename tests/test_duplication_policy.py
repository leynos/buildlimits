"""The allowlist does not jointly exempt the drain command and its ports.

This is a configuration-shape check: it mirrors the pinned gate's key matching.
The behavioural negative check is the scratch-repository detector run recorded
in the pull request description; the suite does not execute the external gate.
"""

import tomllib
from pathlib import Path, PurePosixPath

_LOCATIONS = (
    ("buildlimits/server_drain.py", "release_drained_tokens"),
    ("buildlimits/drain_ports.py", "drain_observation"),
)


def _entry_keys(entry: dict[str, object]) -> tuple[str, ...]:
    """Return the string keys one allow entry names.

    Parameters
    ----------
    entry : dict[str, object]
        One ``tool.duplication_gate.allow`` table.

    Returns
    -------
    tuple[str, ...]
        Its ``members`` strings and optional ``unit`` key.
    """
    members = entry.get("members", ())
    keys = (
        tuple(key for key in members if isinstance(key, str))
        if isinstance(members, list)
        else ()
    )
    unit = entry.get("unit")
    return (*keys, unit) if isinstance(unit, str) else keys


def _key_matches(key: str, path: str, name: str) -> bool:
    """Mirror the pinned gate's ``path[::name]`` key matching.

    Parameters
    ----------
    key : str
        One allow key.
    path : str
        The finding's repository-relative path.
    name : str
        The finding's unit name.

    Returns
    -------
    bool
        Whether the key covers that location.
    """
    glob, _, required = key.partition("::")
    if required and required != name:
        return False
    return PurePosixPath(path).full_match(glob)


def test_a_duplicate_body_across_the_drain_command_and_ports_blocks() -> None:
    """No allow entry may cover both; the detector run is recorded in the PR."""
    repository = Path(__file__).resolve().parents[1]
    config = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))
    entries = config["tool"]["duplication_gate"].get("allow", ())

    for entry in entries:
        keys = _entry_keys(entry)
        if all(
            any(_key_matches(key, path, name) for key in keys)
            for path, name in _LOCATIONS
        ):
            msg = "a duplicate body across the drain command and ports must block"
            raise AssertionError(msg)
