"""Standalone setup is explicit, repeatable and leaves unrelated files intact."""

import sys
import tomllib
from pathlib import Path

import pytest

from buildlimits import config, setup_cli


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Select an isolated home and a non-default configuration directory."""
    root = tmp_path / "custom %h path"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(setup_cli, "_check_host", lambda _: None)
    return root


def test_preview_is_inert(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A tool installation can preview local mode without optional binaries."""
    assert setup_cli.main(["--render"]) == 0
    output = capsys.readouterr().out
    assert "custom %%h path" in output
    assert str(Path(sys.executable).parent / "build-limits-supervisor") in output
    assert not home.exists()


def test_repeat_after_interruption_preserves_existing_files(home: Path) -> None:
    """Missing units can be installed again without rewriting any survivors."""
    cargo = home.parent / ".cargo/config.toml"
    cargo.parent.mkdir()
    cargo.write_text('[build]\nrustc-wrapper = "other"')
    assert setup_cli.main(["--apply"]) == 0
    units = home / "systemd/user"
    retained = units / "buildlimits-supervisor.service"
    before = retained.stat()
    missing = units / "buildlimits.slice"
    missing.unlink()
    assert setup_cli.main(["--apply"]) == 0
    assert missing.is_file()
    assert retained.stat().st_ino == before.st_ino
    assert retained.stat().st_mtime_ns == before.st_mtime_ns
    assert tomllib.loads(cargo.read_text())["build"]["rustc-wrapper"] == "other"
    assert not list(units.glob("*sccache*"))
    assert not list(units.glob("*.timer"))


def test_conflict_precedes_all_writes(home: Path) -> None:
    """An existing role-owned config stops installation before any unit appears."""
    path = home / "buildlimits/supervisor.toml"
    path.parent.mkdir(parents=True)
    path.write_text("slots = 6")
    assert setup_cli.main(["--apply"]) == 2
    assert not (home / "systemd").exists()
    assert path.read_text() == "slots = 6"


@pytest.mark.parametrize(
    ("arguments", "cache", "pool"),
    [
        ([], "direct", "local"),
        (["--guildmaster", "/dev/guild"], "direct", "guildmaster"),
        (["--sccache", "--history"], "sccache", "local"),
        (["--kache", "/run/kache.sock"], "kache", "local"),
    ],
)
def test_selected_mode_loads(
    home: Path, arguments: list[str], cache: str, pool: str
) -> None:
    """Exercise the supervisor's own configuration decoder on installed files."""
    if cache != "direct":
        (home.parent / cache).symlink_to(sys.executable)
    assert setup_cli.main(["--apply", "--slots", "3", *arguments]) == 0
    settings = config.load(home / "buildlimits/supervisor.toml")
    assert settings.pool_backend == pool
    assert settings.cache_mode == cache
    assert settings.slots == 3
    units = home / "systemd/user"
    assert (units / "buildlimits-sccache.service").exists() == (cache == "sccache")
    assert (units / "buildlimits-outcome-archive.timer").exists() == (
        settings.cache_outcomes == "record"
    )


@pytest.mark.parametrize("arguments", [["--slots", "0"], ["--history"], ["--kache", "x"]])
def test_invalid_options_are_rejected(home: Path, arguments: list[str]) -> None:
    """Reject unsupported combinations even before writing a partial setup."""
    with pytest.raises(SystemExit) as error:
        setup_cli.main(["--apply", *arguments])
    assert error.value.code == 2
    assert not home.exists()
