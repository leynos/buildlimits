"""The archive and retain units, commands and report lines the guide shows.

Each example an operator copies is exercised here: its ExecStart is a
subcommand the parser accepts, its timer is daily and persistent, and a report
line it quotes is one the renderer actually prints.
"""

import typing as typ

from test_users_guide_examples import (
    _NOW,
    ARCHIVE_COMMANDS,
    ARCHIVE_ENABLE,
    ARCHIVE_SERVICE,
    ARCHIVE_TIMER,
    RETAIN_CLOCK_SKEW,
    RETAIN_COMMANDS,
    RETAIN_ENABLE,
    RETAIN_REPORT,
    RETAIN_SERVICE,
    RETAIN_TIMER,
    RETAIN_UNFINISHED_TRIM,
    _assert_daily_persistent_timer,
    _assert_enable_names_timer,
    _assert_oneshot_service,
    _assert_parser_accepts_every,
    _marked_example,
)

from buildlimits.outcome_archive_render import write_report
from buildlimits.outcome_archive_report import RunReport


def _rendered(capsys: pytest.CaptureFixture[str], report: RunReport) -> list[str]:
    """Render one report and return its lines.

    Returns
    -------
    list[str]
        The plain report's lines, without their trailing newlines.
    """
    write_report(report, as_json=False)
    return capsys.readouterr().out.splitlines()


if typ.TYPE_CHECKING:
    import pytest


def test_the_archive_service_runs_a_subcommand_the_command_accepts() -> None:
    """The unit's ExecStart is a command line this package's parser accepts."""
    _assert_oneshot_service(
        ARCHIVE_SERVICE, memory="512M", timeout="2h", operation="run"
    )


def test_the_archive_timer_is_daily_and_persistent() -> None:
    """A missed daily firing is caught up at the next start."""
    _assert_daily_persistent_timer(ARCHIVE_TIMER)


def test_the_archive_enable_example_names_the_timer_it_defines() -> None:
    """The enable command is the timer unit the guide installs."""
    _assert_enable_names_timer(
        ARCHIVE_ENABLE, ARCHIVE_TIMER, "buildlimits-outcome-archive.timer"
    )


def test_the_archive_command_example_uses_subcommands_the_parser_accepts() -> None:
    """Every documented invocation is one the command actually accepts."""
    _assert_parser_accepts_every(
        ARCHIVE_COMMANDS, [("inspect",), ("run", "--dry-run"), ("run",)]
    )


def test_the_retain_service_runs_the_operation_the_command_accepts() -> None:
    """The unit's ExecStart is the retention subcommand, not archival."""
    _assert_oneshot_service(
        RETAIN_SERVICE, memory="512M", timeout="1h", operation="retain"
    )


def test_the_retain_timer_is_daily_and_persistent() -> None:
    """A missed daily retention firing is caught up at the next start."""
    _assert_daily_persistent_timer(RETAIN_TIMER)


def test_the_retain_enable_example_names_the_timer_it_defines() -> None:
    """The enable command is the retention timer the guide installs."""
    _assert_enable_names_timer(
        RETAIN_ENABLE, RETAIN_TIMER, "buildlimits-outcome-retain.timer"
    )


def test_the_retain_command_example_uses_subcommands_the_parser_accepts() -> None:
    """Every documented retention invocation is one the command accepts."""
    _assert_parser_accepts_every(
        RETAIN_COMMANDS, [("retain", "--dry-run"), ("retain",)]
    )


def test_the_guide_shows_the_retention_report_lines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The documented opening lines are the renderer's opening lines."""
    report = RunReport(
        status="ok",
        operation="retain",
        started_at=_NOW,
        finished_at=_NOW,
    )
    lines = _rendered(capsys, report)
    documented = _marked_example(RETAIN_REPORT, "text").splitlines()

    assert lines[: len(documented)] == documented, (
        "the report labels the operation exactly as documented"
    )


def test_the_guide_shows_the_clock_skew_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The documented withholding line is what a skewed execution prints."""
    report = RunReport(
        status="ok",
        operation="retain",
        clock_skew=True,
        cutoff=None,
        started_at=_NOW,
        finished_at=_NOW,
    )
    lines = _rendered(capsys, report)
    documented = _marked_example(RETAIN_CLOCK_SKEW, "text").strip()

    assert documented in lines, "the withholding line is printed verbatim"
    assert "cutoff: withheld by clock skew" in lines, (
        "the cutoff line names the guard rather than disabled age eviction"
    )


def test_the_guide_shows_the_unfinished_sealed_trim_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An inventory with a marked rewrite prints the documented diagnostic."""
    report = RunReport(
        status="ok",
        sealed_replacing=(3,),
        started_at=_NOW,
        finished_at=_NOW,
    )
    lines = _rendered(capsys, report)
    documented = _marked_example(RETAIN_UNFINISHED_TRIM, "text").strip()

    assert documented in lines, "the diagnostic is printed verbatim"
