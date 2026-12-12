"""Admission-priority settings: off by default, validated when written (#109)."""

from pathlib import Path

import pytest

from buildlimits import config, config_priority
from buildlimits.admission import Admission


def _load(tmp_path: Path, text: str) -> config.SupervisorConfig:
    """Write one document and load it."""
    path = tmp_path / "s.toml"
    path.write_text(text)
    return config.load(path)


def test_priority_is_off_by_default(tmp_path: Path) -> None:
    """With nothing written the queue is first-in, first-out."""
    settings = config.load(tmp_path / "absent.toml")

    assert settings.admission_priority == "off", "the switch defaults to off"
    assert settings.priority_max_bypass == config_priority.DEFAULT_MAX_BYPASS, (
        "the bound defaults to the RFC 0002 proposal"
    )
    assert config_priority.effective_max_bypass(settings) == 0, (
        "an off switch means no promotion is ever allowed"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('admission_priority = "gating"\npriority_max_bypass = 7\n', 7),
        ('admission_priority = "off"\npriority_max_bypass = 7\n', 0),
    ],
)
def test_the_bound_applies_only_while_the_switch_is_on(
    tmp_path: Path, text: str, expected: int
) -> None:
    """A rollback that only flips the switch must still load, and mean FIFO."""
    settings = _load(tmp_path, text)

    assert config_priority.effective_max_bypass(settings) == expected, (
        "the bound does nothing while the switch is off"
    )


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ('admission_priority = "always"\n', "admission_priority must be one of"),
        ("admission_priority = true\n", "has the wrong type"),
        ("priority_max_bypass = 0\n", "priority_max_bypass must be between 1 and"),
        ("priority_max_bypass = -3\n", "priority_max_bypass must be between 1 and"),
        (
            f"priority_max_bypass = {config_priority.MAX_BYPASS + 1}\n",
            "priority_max_bypass must be between 1 and",
        ),
        ("priority_max_bypass = 2.5\n", "has the wrong type"),
        ("priority_max_bypass = true\n", "has the wrong type"),
    ],
)
def test_invalid_priority_documents_are_refused(
    tmp_path: Path, text: str, fragment: str
) -> None:
    """Each mistake is refused with a message naming the setting."""
    with pytest.raises(config.ConfigError, match=fragment):
        _load(tmp_path, text)


def test_the_bound_reaches_the_admission_core() -> None:
    """The supervisor builds admission from the effective bound."""
    settings = config.SupervisorConfig(
        admission_priority="gating", priority_max_bypass=3
    )

    admission = Admission(priority=config_priority.priority_for(settings))

    assert admission.priority.max_bypass == 3, "admission carries the bound"
    off = Admission(priority=config_priority.priority_for(config.SupervisorConfig()))
    assert off.priority.max_bypass == 0, "and zero when the switch is off"
