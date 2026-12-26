"""Supervisor settings stay independent of host discovery."""

import ast
import contextlib
import os
from pathlib import Path
from unittest import mock

import pytest

from buildlimits import config, settings


def test_explicit_context_survives_host_changes(tmp_path: Path) -> None:
    """A discovered context freezes every path, including the socket override."""
    raw = {"device": "relative", "cache_mode": "direct"}
    environment = {"XDG_RUNTIME_DIR": "/run/one", "BUILD_LIMITS_SOCKET": "/override"}
    with mock.patch.dict(os.environ, environment):
        defaults = config.SupervisorConfig()
        expected = settings.validate(settings.from_mapping(raw, defaults))
        path = tmp_path / "settings.toml"
        path.write_text('socket_path = "/explicit"', encoding="utf-8")
        assert config.load(path).socket_path == Path("/explicit"), "file wins"

    with (
        contextlib.chdir(tmp_path),
        mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/two"}, clear=True),
    ):
        assert settings.validate(settings.from_mapping(raw, defaults)) == expected, (
            "materialization must use only the supplied context"
        )
        assert config.load(None).socket_path != expected.socket_path, "reload discovers"
    assert expected.device == Path("relative"), "relative paths stay lexical"
    assert expected.socket_path == Path("/override"), "the override wins"
    assert expected.lock_path == Path("/run/one/buildlimits/supervisor.lock"), (
        "the lock follows XDG independently of the override"
    )


@pytest.mark.parametrize("payload", [b"invalid =", b"\xff"])
def test_bad_file_names_source(tmp_path: Path, payload: bytes) -> None:
    """Malformed TOML and undecodable input both identify the failing file."""
    path = tmp_path / "settings.toml"
    path.write_bytes(payload)
    with pytest.raises(config.ConfigError, match="cannot read") as caught:
        config.load(path)
    assert str(path) in str(caught.value), "diagnostic needs the source path"


def test_settings_import_no_discovery_adapters() -> None:
    """Check both import styles, including package-level aliases."""
    tree = ast.parse(Path(settings.__file__).read_text(encoding="utf-8"))
    imports = {
        name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in (
            [node.module]
            if isinstance(node, ast.ImportFrom)
            and node.module not in {None, "buildlimits"}
            else [alias.name for alias in node.names]
        )
        if name
    }
    forbidden = {"os", "tomllib", "config", "oom_rank"}
    modules = {name.removeprefix("buildlimits.").split(".")[0] for name in imports}
    assert not modules & forbidden, "settings must not depend on host discovery"
