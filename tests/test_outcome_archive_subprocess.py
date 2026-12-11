"""The archive command as a timer runs it: a real process with a real status.

The in-process command tests exercise parsing and rendering, but a systemd
timer starts a separate process and records only its exit status. These tests
launch the installed console script, and the module form as its documented
fallback, then observe the status and the store the next firing would find.
A first run is held at the archive lock while a second one starts, so the busy
status is proved across processes rather than within one.
"""

import json
import subprocess
import sys
from pathlib import Path

from archive_cli_helpers import (
    REPO_ROOT,
    SCRIPT,
    command_arguments,
    sealed_source,
    unflushed_environment,
    write_config,
)
from archive_lock_barrier import held_run
from outcome_archive_helpers import NOW, policy, records, write
from segment_test_helpers import document

from buildlimits.outcome_archive_lock import ArchiveLock
from buildlimits.outcome_segments import SegmentLayout


def _invoke(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the installed command with ``arguments`` and capture its output.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished process, its status and its captured output.
    """
    return subprocess.run(
        [SCRIPT, *arguments],
        cwd=REPO_ROOT,
        env=unflushed_environment(),
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_installed_command_inspects_dry_runs_and_archives(
    tmp_path: Path,
) -> None:
    """The timer's entry point reports, plans and then publishes in turn."""
    store = tmp_path / "cache-outcomes.jsonl"
    write(store, records(NOW, 3), policy(1))
    config = write_config(tmp_path / "supervisor.toml")
    layout = SegmentLayout.beside(store)
    arguments = command_arguments(store, config)

    inspected = _invoke("inspect", *arguments, "--json")

    assert inspected.returncode == 0, inspected.stderr
    inspected_report = json.loads(inspected.stdout)
    assert inspected_report["dry_run"] is True, "inspection executes nothing"
    assert inspected_report["plan"]["archive"] == 3, "each sealed source is planned"

    dry = _invoke("run", "--dry-run", *arguments)

    assert dry.returncode == 0, dry.stderr
    assert "dry run: no file was changed" in dry.stdout, "the marker is explicit"
    assert not list(layout.archive_dir.glob("*.jsonl.xz")), (
        "the dry run publishes nothing"
    )

    ran = _invoke("run", *arguments)

    assert ran.returncode == 0, ran.stderr
    assert "status: ok" in ran.stdout, "the run reports success"
    assert len(list(layout.archive_dir.glob("*.jsonl.xz"))) == 3, (
        "every sealed source is archived"
    )
    assert not list(layout.sealed_dir.glob("*.jsonl")), "the sources are released"


def test_the_module_form_runs_the_same_command(tmp_path: Path) -> None:
    """``python -m buildlimits.outcome_archive_cli`` is a supported launch."""
    store = tmp_path / "cache-outcomes.jsonl"
    write(store, records(NOW, 1), policy(1))
    config = write_config(tmp_path / "supervisor.toml")

    finished = subprocess.run(
        [
            sys.executable,
            "-m",
            "buildlimits.outcome_archive_cli",
            "inspect",
            *command_arguments(store, config),
            "--json",
        ],
        cwd=REPO_ROOT,
        env=unflushed_environment(),
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert finished.returncode == 0, finished.stderr
    assert json.loads(finished.stdout)["status"] == "ok", "the same store is reported"


def test_a_corrupt_source_exits_three(tmp_path: Path) -> None:
    """A segment that cannot be decoded is an operator-actionable failure."""
    store = tmp_path / "cache-outcomes.jsonl"
    sealed_source(store, 1, b"not a header\n")
    config = write_config(tmp_path / "supervisor.toml")

    finished = _invoke("run", *command_arguments(store, config))

    assert finished.returncode == 3, finished.stderr
    assert "status: corrupt" in finished.stdout, "the status is printed"
    assert "failure: sequence 1: corrupt" in finished.stdout, "the reason is bounded"


def test_a_lock_held_by_another_process_exits_seventy_five(
    tmp_path: Path,
) -> None:
    """A concurrent run is retryable across processes, never waited on."""
    store = tmp_path / "cache-outcomes.jsonl"
    sealed_source(store, 1, document(records(NOW, 1)))
    config = write_config(tmp_path / "supervisor.toml")
    layout = SegmentLayout.beside(store)

    with ArchiveLock(layout.lock_file):
        finished = _invoke("run", *command_arguments(store, config))

    assert finished.returncode == 75, finished.stderr
    assert "status: busy" in finished.stdout, "the status is printed"
    assert "reason: busy" in finished.stdout, "the reason is closed"


def test_two_real_runs_do_not_archive_at_once(tmp_path: Path) -> None:
    """A second timer firing during a run reports busy instead of racing.

    The first run is the installed command, held by an explicit barrier at the
    moment it takes the archive lock. It keeps the lock until the test has the
    second command's busy status, so the overlap does not depend on how long
    the first run's work takes or on when the test is scheduled.
    """
    store = tmp_path / "cache-outcomes.jsonl"
    write(store, records(NOW, 3), policy(1))
    config = write_config(tmp_path / "supervisor.toml")
    layout = SegmentLayout.beside(store)
    arguments = command_arguments(store, config)

    with held_run(tmp_path, arguments) as first:
        second = _invoke("run", *arguments)
        first_status = first.finish()

    assert second.returncode == 75, second.stderr
    assert "status: busy" in second.stdout, "the overlapping run reports busy"
    assert first_status == 0, first.errors_path.read_text(encoding="utf-8")
    assert "status: ok" in first.output_path.read_text(encoding="utf-8"), (
        "the first run completes its work"
    )
    assert not list(layout.sealed_dir.glob("*.jsonl")), (
        "the first run archived the whole history"
    )
