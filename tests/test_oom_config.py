"""The ``compiler_oom_score_adj`` setting: default, override and range."""

from pathlib import Path

import pytest

from buildlimits import config


def _load(tmp_path: Path, text: str) -> config.SupervisorConfig:
    """Write one document and load it."""
    path = tmp_path / "s.toml"
    path.write_text(text)
    return config.load(path)


def test_the_score_defaults_without_a_file(tmp_path: Path) -> None:
    """An unconfigured supervisor ranks compiles at 800."""
    assert config.load(tmp_path / "absent.toml").compiler_oom_score_adj == 800, (
        "the default is the documented score"
    )


@pytest.mark.parametrize("score", [0, 100, 650, 1000])
def test_a_score_in_range_is_read_from_the_file(tmp_path: Path, score: int) -> None:
    """Every score the kernel's range allows above zero is accepted."""
    settings = _load(tmp_path, f"compiler_oom_score_adj = {score}\n")
    assert settings.compiler_oom_score_adj == score, "the file's score is used"


@pytest.mark.parametrize(
    "literal",
    ["-1", "1001", "-1000", '"800"', "true", "800.5"],
    ids=["negative", "above-range", "far-negative", "string", "boolean", "fraction"],
)
def test_an_invalid_score_is_refused(tmp_path: Path, literal: str) -> None:
    """A score out of range, or of the wrong type, is an error, not a coercion.

    A negative score would rank a compile below the control plane and needs
    privilege; one above 1000 is not a score.
    """
    with pytest.raises(config.ConfigError, match="compiler_oom_score_adj"):
        _load(tmp_path, f"compiler_oom_score_adj = {literal}\n")
