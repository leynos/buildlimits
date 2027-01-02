"""The line that says what the supervisor is about to admit, word for word."""

import typing as typ
from pathlib import Path

import pytest

from buildlimits.config import SupervisorConfig
from buildlimits.startup import announce_admission


@pytest.mark.parametrize(
    ("chosen", "expected"),
    [
        (
            {"pool_backend": "guildmaster", "cache_mode": "sccache", "slots": 3},
            (
                "admitting up to 3 compiler group(s) from "
                "guildmaster (/dev/example-pool); cache mode sccache"
            ),
        ),
        (
            {"pool_backend": "local", "cache_mode": "direct", "slots": 5},
            "admitting up to 5 compiler group(s) from local; cache mode direct",
        ),
    ],
    ids=["device-named", "no-device"],
)
def test_the_admission_line_names_the_pool_and_only_a_device_pool_its_device(
    tmp_path: Path, chosen: dict[str, typ.Any], expected: str
) -> None:
    """The slot count, the backend, its device and the cache mode are all said."""
    settings = SupervisorConfig(
        socket_path=tmp_path / "supervisor.sock",
        device=Path("/dev/example-pool"),
        **chosen,
    )
    lines: list[str] = []

    announce_admission(settings, lines.append)

    assert lines == [expected], "one line, exactly"
