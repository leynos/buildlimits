"""The user's guide's tested examples must name what the code reads."""

import configparser
import datetime as dt
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

from outcome_retention_helpers import ROHGA_MAX_BYTES

from buildlimits import config, outcome_archive_cli
from buildlimits.drain_guidance import PENDING_LIVE_WORK_ACTION
from buildlimits.journal_policy import ROUTINE_LINES_VARIABLE
from buildlimits.outcome_record_encode import header_floor_bytes
from buildlimits.outcome_record_format import MAX_COMPACT_BYTES
from buildlimits.outcome_retention import policy_from_settings
from buildlimits.predict import benchmark_cli, dataset_cli
from buildlimits.status_render import render

_NOW = dt.datetime(2026, 11, 19, tzinfo=dt.UTC)

GUIDE = Path(__file__).parents[1] / "docs" / "users-guide.md"
DROP_IN = "buildlimits-routine-lines-drop-in"
PREDICT_EXAMPLE = "buildlimits-predict-commands"
ARCHIVE_SERVICE = "buildlimits-outcome-archive-service"
ARCHIVE_TIMER = "buildlimits-outcome-archive-timer"
ARCHIVE_ENABLE = "buildlimits-outcome-archive-enable"
ARCHIVE_COMMANDS = "buildlimits-outcome-archive-commands"
RETAIN_SERVICE = "buildlimits-outcome-retain-service"
RETAIN_TIMER = "buildlimits-outcome-retain-timer"
RETAIN_ENABLE = "buildlimits-outcome-retain-enable"
RETAIN_COMMANDS = "buildlimits-outcome-retain-commands"
RETAIN_REPORT = "buildlimits-outcome-retain-report"
RETAIN_CLOCK_SKEW = "buildlimits-outcome-retain-clock-skew"
RETAIN_UNFINISHED_TRIM = "buildlimits-outcome-retain-unfinished-trim"
RETENTION_EXAMPLE = "buildlimits-cache-outcomes-retention"
RECOVERY_STATUS = "buildlimits-recovery-status"
LIVE_SCORES = "buildlimits-oom-rank-live-scores"


def _marked_example(identifier: str, language: str) -> str:
    """Load one marked example from the shipped guide.

    Parameters
    ----------
    identifier : str
        The stable identifier in the example's marker comment.
    language : str
        The fence language the marker must be followed by.

    Returns
    -------
    str
        The example's body, without its fence lines.
    """
    text = GUIDE.read_text(encoding="utf-8")
    marker = f"<!-- tested-example: {identifier} -->"
    assert text.count(marker) == 1, (
        "each tested example is identified by exactly one marker, so a "
        "duplicate cannot hide behind the first one"
    )
    start = text.index(marker) + len(marker)
    opening = f"\n```{language}\n"
    assert text.startswith(opening, start), (
        "the marker is followed immediately by its fenced example"
    )
    body, _fence, _rest = text[start + len(opening) :].partition("\n```")
    return body


def test_the_routine_line_drop_in_sets_the_switch_the_supervisor_reads() -> None:
    """The guide's drop-in names the start-up variable that turns lines on."""
    body = _marked_example(DROP_IN, "ini")
    assert body.startswith("[Service]\nEnvironment="), (
        "the example is a user-unit drop-in"
    )
    variable, _equals, value = body.partition("Environment=")[2].partition("=")
    assert variable == ROUTINE_LINES_VARIABLE, (
        "the guide names the variable the supervisor reads"
    )
    assert value == "1", "the example requests the routine lines"


def _example_commands(body: str) -> dict[str, tuple[str, ...]]:
    """Return each command's arguments, keyed by the program that runs them.

    A trailing backslash continues a command on the next line, so the lines are
    joined before they are split. Reading one command's arguments as a whole is
    what stops a longer path from satisfying a shorter one's assertion.

    Returns
    -------
    dict[str, tuple[str, ...]]
        The arguments of each command in the example, in the order written.
    """
    joined = body.replace("\\\n", " ")
    commands: dict[str, tuple[str, ...]] = {}
    for line in joined.splitlines():
        arguments = tuple(line.split())
        if arguments:
            commands[arguments[0]] = arguments[1:]
    return commands


def test_the_predict_example_names_the_default_paths_the_commands_use() -> None:
    """The guide's explicit paths are the defaults the commands would apply.

    A change to either default would silently make the published run write
    somewhere other than the paths a reader copies, so the example pins them.
    Each command is compared as a whole, so the dataset command's longer output
    path cannot stand in for the benchmark command's shorter one.
    """
    commands = _example_commands(_marked_example(PREDICT_EXAMPLE, "bash"))

    assert commands["build-limits-predict-dataset"] == (
        "--output",
        str(dataset_cli.DEFAULT_OUTPUT),
    ), "the dataset example writes the snapshot default"
    assert commands["build-limits-predict-benchmark"] == (
        "--snapshot",
        str(benchmark_cli.DEFAULT_SNAPSHOT),
        "--output",
        str(benchmark_cli.DEFAULT_OUTPUT_DIR),
    ), "the benchmark example reads the snapshot and writes the report defaults"


def _ini_values(body: str) -> dict[str, tuple[str, ...]]:
    """Return every ``Key=Value`` pair in an INI example, grouped by key.

    Returns
    -------
    dict[str, tuple[str, ...]]
        Each key's values in the order written, so a duplicated key is visible
        rather than silently collapsed.
    """
    values: dict[str, list[str]] = {}
    for line in body.splitlines():
        key, equals, value = line.partition("=")
        if equals and not line.lstrip().startswith(("#", ";")):
            values.setdefault(key.strip(), []).append(value.strip())
    return {key: tuple(items) for key, items in values.items()}


def test_the_retention_example_states_the_policy_it_documents(
    tmp_path: Path,
) -> None:
    """The guide's copyable keys are the policy the archiver applies.

    A reader copies this block into a host's ``supervisor.toml``, so the file
    it produces must load as the thirty-day, fifteen-gigabyte policy with no
    count cap. Loading the published example rather than a copy keeps the
    documented text and the tested text the same one.
    """
    path = tmp_path / "supervisor.toml"
    path.write_text(_marked_example(RETENTION_EXAMPLE, "toml"), encoding="utf-8")

    policy = policy_from_settings(
        config.load(path),
        header_floor=header_floor_bytes(),
        segment_limit=MAX_COMPACT_BYTES,
    )

    assert policy.max_age == dt.timedelta(days=30), "the example asks for 30 days"
    assert policy.max_bytes == ROHGA_MAX_BYTES, "and fifteen decimal gigabytes"
    assert policy.max_records is None, "with no count cap to truncate history"
    assert policy.is_segmented is True, "the budget rotates the active file"


def _assert_oneshot_service(
    identifier: str, *, memory: str, timeout: str, operation: str
) -> None:
    """Assert one marked example is a oneshot unit the command accepts."""
    values = _ini_values(_marked_example(identifier, "ini"))
    (exec_start,) = values["ExecStart"]
    program, *arguments = exec_start.split()

    assert program.endswith("/build-limits-outcome-archive"), (
        "the unit runs the archiver this guide documents"
    )
    outcome_archive_cli._build_parser().parse_args(arguments)
    assert arguments[-1] == operation, "the unit performs the documented operation"
    assert values["Type"] == ("oneshot",), "a oneshot unit exits with the run"
    assert values["MemoryMax"] == (memory,), "the unit bounds the peak it was sized for"
    assert values["TimeoutStartSec"] == (timeout,), "the unit allows for a backlog run"


def _assert_daily_persistent_timer(identifier: str) -> dict[str, tuple[str, ...]]:
    """Assert one marked example is a daily timer a missed firing catches up.

    Returns
    -------
    dict[str, tuple[str, ...]]
        The unit's values, for a caller that reads more of them.
    """
    values = _ini_values(_marked_example(identifier, "ini"))

    assert values["OnCalendar"] == ("daily",), "the guide schedules a daily run"
    assert values["Persistent"] == ("true",), "a missed firing still runs"
    assert values["WantedBy"] == ("timers.target",), "enabling the timer starts it"
    return values


def _assert_enable_names_timer(enable: str, timer: str, unit: str) -> None:
    """Assert one marked enable example starts the timer another defines."""
    commands = _example_commands(_marked_example(enable, "bash"))
    values = _assert_daily_persistent_timer(timer)

    assert values["WantedBy"] == ("timers.target",), "the timer is installable"
    assert commands["systemctl"] == ("--user", "enable", "--now", unit), (
        "the unit enabled is the one the previous example writes"
    )


def _assert_parser_accepts_every(
    identifier: str, expected: list[tuple[str, ...]]
) -> None:
    """Assert every documented invocation is one the command accepts."""
    lines = [
        line.split()
        for line in _marked_example(identifier, "bash").splitlines()
        if line.strip()
    ]
    parser = outcome_archive_cli._build_parser()
    invocations = [tuple(line[1:]) for line in lines]

    assert {line[0] for line in lines} == {"build-limits-outcome-archive"}, (
        "every line runs the documented command"
    )
    for arguments in invocations:
        parser.parse_args(list(arguments))
    assert invocations == expected, "the guide shows the documented invocations"


def _joined_example_lines(body: str) -> list[str]:
    """Join the plaintext example's wrapped rows into one line per status row."""
    prefixes = (
        "capacity ",
        "drain ",
        "fallback ",
        "cache ",
        "waiting ",
        "g1 ",
        "g2 ",
    )
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith(prefixes):
            lines.append(line)
        else:
            lines[-1] += f" {line}"
    return lines


def _documented_recovery_state() -> dict[str, object]:
    """Build the supervisor status the guide's retained-drain sample shows."""
    return {
        "capacity": 4,
        "held": 2,
        "healthy": True,
        "caching": True,
        "cache_mode": "sccache",
        "drain_fault_kind": "live_work",
        "drain_fault": (
            "retained detached work: 2 visible compiler root(s) in the live "
            "sccache server, beyond the 1 cached group(s) that may own them"
        ),
        "recovery_action": PENDING_LIVE_WORK_ACTION,
        "recovery_action_is_fallback": True,
        "cache_recovery": {
            "phase": "idle",
            "automatic": True,
            "pending": True,
            "opens_in": 212.0,
            "attempts": 0,
            "retry_in": 0.0,
            "cooling_for": 0.0,
        },
        "queued": [
            {
                "label": "cargo check",
                "directory": "/home/owner/project",
                "waiting_seconds": 9.0,
            }
        ],
        "groups": [
            {
                "group": "g1",
                "state": "server-drain",
                "cached": True,
                "label": "cargo check",
                "directory": "/home/owner/project",
                "running_seconds": 88.0,
            },
            {
                "group": "g2",
                "state": "running",
                "cached": True,
                "label": "cargo build",
                "directory": "/home/owner/other",
                "running_seconds": 30.0,
            },
        ],
    }


def test_the_recovery_status_example_names_the_attribution_evidence() -> None:
    """The guide sample is the renderer's own output for the documented state."""
    lines = _joined_example_lines(_marked_example(RECOVERY_STATUS, "plaintext"))
    assert lines == render(_documented_recovery_state()).splitlines(), (
        "the guide reproduces the renderer's own lines"
    )
    assert lines[0].startswith("capacity 4, held 2, healthy, caching"), (
        "the sample starts with the capacity headline"
    )
    assert "2 visible compiler root(s)" in lines[2], "the root count is shown"
    assert "1 cached group(s)" in lines[2], "the owners are named"


def test_local_pool_quick_start_uses_the_installed_commands() -> None:
    """Parse the standalone examples as the manager, Cargo and supervisor do."""
    unit = configparser.ConfigParser(interpolation=None)
    unit.read_string(_marked_example("buildlimits-local-service", "ini"))
    command = unit["Service"]["ExecStart"].split()
    assert Path(command[0]).name == "build-limits-supervisor", "installed entry point"
    assert command[1:] == ["--config", "%h/.config/buildlimits/supervisor.toml"], (
        "the unit loads the operator's configuration"
    )
    actions = _marked_example("buildlimits-local-activate", "bash").splitlines()
    assert "systemctl --user enable --now buildlimits-supervisor.service" in actions, (
        "activate the installed unit"
    )
    assert actions[-1] == "build-limits-status --json", "check status before wrapping"
    cargo = tomllib.loads(_marked_example("buildlimits-local-cargo", "toml"))
    assert cargo["build"]["rustc-wrapper"] == "build-limits-rustc", "compiler wrapper"
    assert cargo["build"]["rustdoc"] == "build-limits-rustdoc", "documentation wrapper"
    raw = tomllib.loads(_marked_example("buildlimits-local-pool", "toml"))
    settings = config.validate(config.from_mapping(raw))
    assert settings.pool_backend == "local", "no shared device is required"
    assert settings.slots == 2 and settings.cache_mode == "direct", "two direct slots"


def test_the_live_score_example_prints_each_running_compiler_score(
    tmp_path: Path,
) -> None:
    """The guide's loop reports the score of every compiler ``pgrep`` names.

    A stand-in ``pgrep`` answers only the documented query, with this process
    and its parent, so that other compiles on the host cannot change the result.
    """
    pids = (os.getpid(), os.getppid())
    stand_in = tmp_path / "pgrep"
    stand_in.write_text(
        '#!/bin/sh\n[ "$*" = "-x rustc" ] || exit 2\n'
        f"printf '%s\\n' {pids[0]} {pids[1]}\n",
        encoding="ascii",
    )
    stand_in.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None, "the example is a bash example"

    run = subprocess.run(
        [bash, "-c", _marked_example(LIVE_SCORES, "bash")],
        env={"PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    scores = [
        Path(f"/proc/{pid}/oom_score_adj").read_text(encoding="ascii").strip()
        for pid in pids
    ]
    assert run.stdout.splitlines() == [
        f"{pid} {score}" for pid, score in zip(pids, scores, strict=True)
    ], "one line for each compiler, naming it and its score"
    assert not run.stderr, run.stderr
