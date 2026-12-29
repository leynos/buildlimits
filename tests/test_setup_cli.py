"""Standalone setup is explicit, repeatable and leaves unrelated files intact.

Exercise preview, publication and refusal with packaged assets, files and probes.
"""

import collections.abc as cabc
import dataclasses as dc
import importlib.metadata
import json
import os
import resource
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from test_unit_file_contract import parse_unit

from buildlimits import (
    config,
    outcome_archive_cli,
    outcome_retention,
    service,
    setup_activation,
    setup_cli,
    setup_manager,
    setup_options,
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Select an isolated home and a non-default configuration directory."""
    root = tmp_path / "custom %h path"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    monkeypatch.setenv("PATH", str(tmp_path))
    return root


def _setup_inputs(root: Path, problem: str = "") -> setup_cli.Inputs:
    """Supply resource readers and a separate explicit activation dependency.

    Returns
    -------
    setup_cli.Inputs
        Isolated command inputs that never reach the real manager.
    """
    probe = setup_manager.HostProbe(
        has_controllers=lambda: problem != "cgroup",
        has_manager_socket=lambda: problem != "manager",
        device_ready=lambda _: problem != "device",
        is_socket=lambda _: problem != "daemon",
    )
    inputs = setup_cli.system_inputs()
    env = {"HOME": str(root.parent), "XDG_CONFIG_HOME": str(root)}
    limit = 1024 if problem == "limit" else 65536
    host = dc.replace(
        inputs.host,
        probe=lambda _: probe,
        activate=lambda: (limit, [root / "systemd/user"]),
    )
    context = dc.replace(inputs.context, env=env, home=root.parent)
    return dc.replace(inputs, context=context, host=host)


def _expect_setup(
    *arguments: str, expected: int = 0, inputs: setup_cli.Inputs | None = None
) -> None:
    """Check an invocation through explicitly injected command dependencies."""
    selected = (
        _setup_inputs(Path(os.environ["XDG_CONFIG_HOME"])) if inputs is None else inputs
    )
    assert setup_cli.main(arguments, inputs=selected) == expected, (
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
        "use the console script recorded by this isolated installation"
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


def _unit_arguments(home: Path, name: str) -> list[str]:
    """Decode a rendered service command, e.g. the archive timer's arguments.

    Returns
    -------
    list[str]
        Command arguments after the console script.
    """
    unit = home / f"systemd/user/buildlimits-{name}.service"
    command = unit.read_text().split("ExecStart=")[1].splitlines()[0]
    return shlex.split(command.replace("%%", "%"))[1:]


def test_timer_refuses_missing_configuration(home: Path) -> None:
    """The rendered timer command cannot maintain history under defaults."""
    (home.parent / "sccache").symlink_to(sys.executable)
    _expect_setup("--apply", "--sccache", "--history")
    arguments = _unit_arguments(home, "outcome-archive")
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

    def query(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Return the isolated manager's identity and unit search paths."""
        value = (
            {"type": "as", "data": list(map(str, paths))}
            if argv[-1] == "UnitPath"
            else {"type": "u", "data": [777]}
        )
        return subprocess.CompletedProcess(list(argv), 0, json.dumps(value), "")

    def limits(pid: int, kind: int) -> tuple[int, int]:
        """Read the selected manager process's soft and hard limits.

        Returns
        -------
        tuple[int, int]
        """
        assert (pid, kind) == (777, resource.RLIMIT_NOFILE), (
            "read the descriptor limit of the process owning the manager bus name"
        )
        return 1024, 1024 if problem == "limit" else 65536

    inputs = _setup_inputs(root)
    inputs = dc.replace(
        inputs,
        host=dc.replace(
            inputs.host,
            activate=lambda: setup_activation.activate_and_read_limits(
                runner=query, prlimit=limits, sleep=lambda _: None
            ),
        ),
    )
    if problem == "usable":
        _expect_setup("--apply", inputs=inputs)
        assert units.is_dir(), "install where the user manager loads units"
    else:
        _expect_setup("--apply", expected=2, inputs=inputs)
        _assert_untouched(root)


def test_generated_supervisor_requires_policy_on_restart(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing a Guildmaster configuration must never allocate a local budget."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(home.parent))
    pools: list[str] = []

    def supervise(settings: config.SupervisorConfig) -> int:
        """Observe the selected pool.

        Returns
        -------
        int
            An orderly stop.
        """
        pools.append(settings.pool_backend)
        return 0

    monkeypatch.setattr(service, "_supervise", supervise)
    _expect_setup("--apply", "--guildmaster", "/dev/guild")
    arguments = _unit_arguments(home, "supervisor")
    assert service.main(arguments) == 0, "configured supervisor starts"
    (home / "buildlimits/supervisor.toml").unlink()
    assert service.main(arguments) == 2, "missing policy blocks restart"
    assert pools == ["guildmaster"], "no local replacement pool may start"


@pytest.mark.parametrize(
    "case",
    [
        ("cgroup", [], "cgroup v2"),
        ("manager", [], "XDG_RUNTIME_DIR"),
        ("limit", [], "LimitNOFILE"),
        ("device", ["--guildmaster", "/dev/guild"], "Guildmaster device"),
        ("daemon", ["--kache", "/run/kache.sock"], "external kache"),
    ],
)
def test_prerequisite_failure_precedes_writes(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, list[str], str],
) -> None:
    """Probe failures identify the resource and refuse publication."""
    problem, arguments, diagnostic = case
    (home.parent / "kache").symlink_to(sys.executable)
    _expect_setup(
        "--apply", *arguments, expected=2, inputs=_setup_inputs(home, problem)
    )
    assert diagnostic in capsys.readouterr().err, "explain the missing prerequisite"
    _assert_untouched(home)


@pytest.mark.parametrize(
    "name",
    [
        "buildlimits-supervisor.service",
        "buildlimits-supervisor.service.d",
        "buildlimits.slice",
        "buildlimits-sccache.service",
        "buildlimits-outcome-archive.service",
        "buildlimits-outcome-archive.timer",
    ],
)
def test_managed_unit_conflict_prevents_partial_apply(
    home: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Preserve differing units, drop-ins, masks and unselected optional units."""
    units = home / "systemd/user"
    units.mkdir(parents=True)
    conflict = units / name
    if name.endswith(".d"):
        conflict.mkdir()
    elif name.endswith(".slice"):
        conflict.symlink_to("/dev/null")
    else:
        conflict.write_text("role-managed")
    before = conflict.lstat().st_ino
    _expect_setup("--apply", expected=2)
    diagnostic = capsys.readouterr().err
    assert name in diagnostic, "name the conflicting destination"
    if conflict.is_symlink():
        assert "symlink" in diagnostic, "identify the masked destination"
    assert list(units.iterdir()) == [conflict], "no partial unit publication"
    assert conflict.lstat().st_ino == before, "preserve the existing destination"
    assert not (home / "buildlimits").exists(), "no partial configuration"


@pytest.mark.parametrize("arguments", [["--sccache"], ["--kache", "/run/kache.sock"]])
def test_missing_cache_command(home: Path, arguments: list[str]) -> None:
    """An unavailable selected cache command blocks publication."""
    _expect_setup("--apply", *arguments, expected=2)
    _assert_untouched(home)


def test_relative_config_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative root cannot select a predictable user unit directory."""
    monkeypatch.setenv("XDG_CONFIG_HOME", home.name)
    _expect_setup("--render", expected=2)
    _assert_untouched(home)


def test_cache_contract_and_policy(home: Path) -> None:
    """Installed units honour the cache barrier, shutdown and retention policy."""
    (home.parent / "sccache").symlink_to(sys.executable)
    _expect_setup("--apply", "--sccache", "--history")
    units = home / "systemd/user"
    supervisor = parse_unit((units / "buildlimits-supervisor.service").read_text())
    cache = parse_unit((units / "buildlimits-sccache.service").read_text())
    assert supervisor["Unit"]["Wants"] == [
        "buildlimits-compilers.slice buildlimits-sccache.service"
    ], "start managed cache and compiler slice"
    service_block = supervisor["Service"]
    command = shlex.split(service_block["ExecStart"][0].replace("%%", "%"))
    files = importlib.metadata.files("buildlimits") or ()
    (recorded,) = (f for f in files if f.name == "build-limits-supervisor")
    assert Path(command[0]) == Path(recorded.locate()).resolve(), (
        "use the recorded supervisor"
    )
    assert service_block["KillMode"] == ["mixed"], "protect placement helpers"
    assert service_block["TimeoutStopSec"] == ["infinity"], "allow graceful drain"
    assert (
        "SCCACHE_SERVER_UDS=%t/buildlimits/sccache.sock"
        in cache["Service"]["Environment"]
    ), "use the managed socket"
    settings = config.load(home / "buildlimits/supervisor.toml")
    defaults = config.SupervisorConfig()
    assert settings.slots == defaults.slots, "use the default slot count"
    assert settings.drain_timeout_seconds == defaults.drain_timeout_seconds, (
        "respect drain policy"
    )
    assert (
        settings.cache_outcomes_max_age_days == outcome_retention.DEFAULT_MAX_AGE_DAYS
    ), "respect age policy"
    assert (
        settings.cache_outcomes_max_bytes == outcome_retention.STANDALONE_MAX_BYTES
    ), "use the opt-in budget"


def test_cache_resolver_refuses_absent_executable() -> None:
    """An injected lookup cannot silently downgrade an explicit selection."""
    with pytest.raises(setup_cli.SetupError, match="Install sccache"):
        setup_options.resolve_cache("sccache", lambda _: None)
