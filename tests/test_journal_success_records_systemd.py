"""Real-journal evidence for summarized and individual success records.

Opt-in, like the other systemd harness tests: run with
``make test-systemd-user`` on a host with a user manager.
"""

import pytest
from harness_processes import journal_records
from systemd_harness import Harness, stop_units, systemd_user_marks, wait_for

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]


def _placement_records(mode: str | None) -> tuple[int, int]:
    """Run one build on an isolated supervisor and stop it.

    Returns
    -------
    tuple[int, int]
        The placements counted on ``gauges`` and the placement spans written.
    """
    harness = Harness(1)
    if mode is not None:
        with (harness.runtime / "supervisor.toml").open("a") as config:
            config.write(f'journal_success_records = "{mode}"\n')
    try:
        harness.start()
        harness.compile("exit 0").wait(timeout=60)
        assert wait_for(lambda: bool(harness.read_metric_events("request_finished"))), (
            harness.journal()
        )
        # The final gauges record is written while the supervisor stops.
        stop_units((harness.unit,))
        assert wait_for(
            lambda: bool(harness.read_metric_events("supervisor_stopped"))
        ), harness.journal()
        counted = sum(
            int(record.get("BUILD_LIMITS_SCOPE_PLACEMENTS", "0"))
            for record in harness.read_metric_events("gauges")
        )
        traced = sum(
            record.get("BUILD_LIMITS_TRACE_OPERATION") == "scope_placement"
            for record in journal_records(harness.unit)
        )
        return counted, traced
    finally:
        harness.close()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, (1, 0)), ("each", (0, 1))],
    ids=["default-summarizes", "each-writes-every-record"],
)
def test_the_journal_holds_what_the_setting_asks_for(
    mode: str | None, expected: tuple[int, int]
) -> None:
    """The default counts a healthy placement; ``each`` writes its span."""
    assert _placement_records(mode) == expected, "counted on gauges, spans written"
