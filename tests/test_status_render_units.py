"""The status text shows pending jobs and an unreadable manager, not only failures."""

from buildlimits.status_render import render
from buildlimits.status_render_units import unit_lines

HEALTHY = {"healthy": True, "capacity": 2, "held": 0, "cache_mode": "direct"}


def test_a_pending_job_is_rendered() -> None:
    """A queued stop of the supervisor is named with its state."""
    jobs = [
        {"unit": "buildlimits-supervisor.service", "type": "stop", "state": "running"}
    ]
    text = render({**HEALTHY, "units": {"failed": [], "jobs": jobs}})
    assert "pending job on buildlimits-supervisor.service: stop (running)" in text, text


def test_an_unreadable_manager_is_rendered() -> None:
    """A manager that cannot be asked is a line, not a silent clean host."""
    text = render({**HEALTHY, "units": {"failed": [], "jobs": [], "error": "no bus"}})
    assert "units unreadable: no bus" in text.splitlines(), text


def test_a_clean_units_section_adds_nothing() -> None:
    """A healthy host's report is unchanged by an empty units section."""
    assert unit_lines({"units": {"failed": [], "jobs": []}}) == [], "no lines"
    assert render({**HEALTHY, "units": {"failed": [], "jobs": []}}) == render(
        HEALTHY
    ), "an empty section does not change the text"
