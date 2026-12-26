"""Standalone setup is explicit, repeatable and leaves unrelated files intact."""

import resource
import shlex
import sys
import tomllib
from pathlib import Path

import pytest

from buildlimits import bus_properties, config, outcome_archive_cli, setup_cli


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Select an isolated home and a non-default configuration directory."""
    root = tmp_path / "custom %h path"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(setup_cli, "_check_host", lambda *_: None)
    return root


def _expect_setup(*arguments: str, expected: int = 0) -> None:
    """Check a setup invocation and report the failing command."""
    assert setup_cli.main(arguments) == expected, (
        f"setup {arguments} expected {expected}"
    )


def _assert_untouched(home: Path) -> None:
    """Check that an inert invocation leaves no configuration directory behind."""
    assert not home.exists(), f"unexpected setup writes under {home}"


def test_preview_is_inert(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A tool installation can preview local mode without optional binaries."""
    _expect_setup("--render")
    output = capsys.readouterr().out
    assert "custom %%h path" in output, "systemd must receive a literal home specifier"
    assert str(Path(sys.executable).parent / "build-limits-supervisor") in output, (
        "use the installed interpreter's sibling console script"
    )
    _assert_untouched(home)


def test_repeat_after_interruption_preserves_existing_files(home: Path) -> None:
    """Missing units can be installed again without rewriting any survivors."""
    cargo = home.parent / ".cargo/config.toml"
    cargo.parent.mkdir()
    cargo.write_text('[build]\nrustc-wrapper = "other"')
    _expect_setup("--apply")
    units = home / "systemd/user"
    retained = units / "buildlimits-supervisor.service"
    before = retained.stat()
    missing = units / "buildlimits.slice"
    missing.unlink()
    _expect_setup("--apply")
    assert missing.is_file(), "retry should restore the missing slice"
    assert retained.stat().st_ino == before.st_ino, "retry must retain existing files"
    assert retained.stat().st_mtime_ns == before.st_mtime_ns, (
        "retry must not rewrite healthy units"
    )
    assert tomllib.loads(cargo.read_text())["build"]["rustc-wrapper"] == "other", (
        "preserve the existing Cargo wrapper"
    )
    assert not list(units.glob("*sccache*")), (
        "direct mode must omit managed cache units"
    )
    assert not list(units.glob("*.timer")), "history maintenance requires opt-in"


def test_conflict_precedes_all_writes(home: Path) -> None:
    """An existing role-owned config stops installation before any unit appears."""
    path = home / "buildlimits/supervisor.toml"
    path.parent.mkdir(parents=True)
    path.write_text("slots = 6")
    _expect_setup("--apply", expected=2)
    assert not (home / "systemd").exists(), (
        "reject conflicts before creating unit directories"
    )
    assert path.read_text() == "slots = 6", "retain the original configuration"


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
    _expect_setup("--apply", "--slots", "3", *arguments)
    settings = config.load(home / "buildlimits/supervisor.toml")
    assert settings.pool_backend == pool, "preserve the selected pool"
    assert settings.cache_mode == cache, "preserve the requested cache mode"
    assert settings.slots == 3, "honour explicit capacity"
    units = home / "systemd/user"
    assert (units / "buildlimits-sccache.service").exists() == (cache == "sccache"), (
        "only managed sccache needs a service"
    )
    assert (units / "buildlimits-outcome-archive.timer").exists() == (
        settings.cache_outcomes == "record"
    ), "history maintenance follows recording policy"


@pytest.mark.parametrize(
    "arguments", [["--slots", "0"], ["--history"], ["--kache", "x"]]
)
def test_invalid_options_are_rejected(home: Path, arguments: list[str]) -> None:
    """Reject unsupported combinations even before writing a partial setup."""
    with pytest.raises(SystemExit) as error:
        setup_cli.main(["--apply", *arguments])
    assert error.value.code == 2, "return the command-line usage status"
    _assert_untouched(home)


def test_timer_refuses_missing_configuration(home: Path) -> None:
    """The rendered timer command cannot maintain history under defaults."""
    (home.parent / "sccache").symlink_to(sys.executable)
    _expect_setup("--apply", "--sccache", "--history")
    unit = home / "systemd/user/buildlimits-outcome-archive.service"
    command = unit.read_text().split("ExecStart=")[1].splitlines()[0]
    arguments = shlex.split(command.replace("%%", "%"))[1:]
    (home / "buildlimits/supervisor.toml").unlink()
    assert outcome_archive_cli.main(arguments) == 2, "reject a missing policy"


@pytest.mark.parametrize(
    "problem", ["limit", "location", "shadow", "drop-in", "type-wide", "usable"]
)
def test_manager_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """Reject manager-specific conflicts even when the shell looks usable."""
    root = tmp_path / "config"
    units = root / "systemd/user"
    other = tmp_path / "override"
    other.mkdir()
    (other / "slice.d").mkdir()
    if problem == "type-wide":
        (other / "slice.d/override.conf").touch()
    if problem == "shadow":
        (other / "buildlimits-supervisor.service").touch()
    if problem == "drop-in":
        (other / "buildlimits-.service.d").mkdir()
    paths = [other] if problem == "location" else [other, units]
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    monkeypatch.setattr(setup_cli, "_check_scripts", lambda _: None)
    monkeypatch.setattr(setup_cli, "_manager_problem", lambda _: None)
    monkeypatch.setattr(
        bus_properties, "manager_identity", lambda _: (777, list(map(str, paths)))
    )

    def limits(pid: int, kind: int) -> tuple[int, int]:
        """Simulate a manager ceiling independent of the shell.

        Returns
        -------
        tuple[int, int]
            Soft and hard limits.
        """
        assert (pid, kind) == (777, resource.RLIMIT_NOFILE), (
            "read the descriptor limit of the process owning the manager bus name"
        )
        return 1024, 1024 if problem == "limit" else 65536

    monkeypatch.setattr(resource, "prlimit", limits)
    if problem == "usable":
        _expect_setup("--apply")
        assert units.is_dir(), "install where the user manager loads units"
    else:
        _expect_setup("--apply", expected=2)
        _assert_untouched(root)
