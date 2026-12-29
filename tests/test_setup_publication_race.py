"""Exercise setup_install publication after destination validation.

The setup contract refuses overwrites even when a new destination appears
between validation and exclusive publication.
"""

from pathlib import Path
from unittest import mock

import pytest

from buildlimits import setup_install
from buildlimits.setup_contract import SetupError


def test_publication_preserves_a_racing_writer(tmp_path: Path) -> None:
    """A destination created after validation survives the exclusive hard link."""
    destination = tmp_path / "new.service"
    link = Path.hardlink_to

    def race(path: Path, staged: Path) -> None:
        """Install the competing bytes immediately before the final link."""
        destination.write_text("competing writer")
        link(path, staged)

    with (
        mock.patch.object(Path, "hardlink_to", race),
        pytest.raises(FileExistsError),
    ):
        setup_install.install(tmp_path, {destination: "proposed"})
    assert destination.read_text() == "competing writer", "preserve racing bytes"
    assert list(tmp_path.iterdir()) == [destination], "remove staging files"


def test_validation_checks_all_conflicts_before_publication(tmp_path: Path) -> None:
    """A late conflict prevents an earlier missing destination from being written."""
    absent = tmp_path / "first.service"
    conflict = tmp_path / "last.service"
    conflict.write_text("existing")
    with pytest.raises(SetupError, match="Conflicting"):
        setup_install.install(tmp_path, {absent: "first", conflict: "replacement"})
    assert not absent.exists(), "validate the whole plan before publishing"
    assert conflict.read_text() == "existing", "preserve the conflict"


def test_destination_created_after_validation_is_refused(tmp_path: Path) -> None:
    """A competing creation before publication selection cannot become success."""
    destination = tmp_path / "new.service"
    validate = setup_install.validate_destinations

    def race(files: dict[Path, str]) -> set[Path]:
        """Create competing bytes after the plan has inspected every path."""
        missing = validate(files)
        destination.write_text("competing writer")
        return missing

    with (
        mock.patch.object(setup_install, "validate_destinations", race),
        pytest.raises(FileExistsError),
    ):
        setup_install.install(tmp_path, {destination: "proposed"})
    assert destination.read_text() == "competing writer", "preserve racing bytes"
