"""Preserve read-only archive access while explicit maintenance policy is absent.

Inspection uses a valid sealed segment and computes its plan
without loading a deployment configuration. Retention starts in an empty
directory so any unexpected maintenance output is visible.
"""

import datetime as dt
from pathlib import Path

import pytest
from archive_cli_helpers import command_arguments, sealed_source
from outcome_test_helpers import records_at
from segment_test_helpers import document

from buildlimits.outcome_archive_cli import main


def test_inspect_allows_missing_explicit_configuration(tmp_path: Path) -> None:
    """Inspection remains available while deployment policy is absent."""
    store = tmp_path / "cache-outcomes.jsonl"
    sealed_source(
        store, 1, document(records_at(dt.datetime(2026, 11, 19, tzinfo=dt.UTC), 1))
    )
    assert (
        main([
            "inspect",
            *command_arguments(store, tmp_path / "missing.toml"),
            "--json",
        ])
        == 0
    ), "inspection never requires the explicit maintenance policy"


def test_retain_refuses_missing_explicit_configuration(tmp_path: Path) -> None:
    """Retention must fail before creating a store or recording a report."""
    arguments = command_arguments(
        tmp_path / "cache-outcomes.jsonl", tmp_path / "missing.toml"
    )
    assert main(["retain", *arguments]) == 2, "reject the absent retention policy"
    assert not list(tmp_path.iterdir()), "the store and report directory stays empty"


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_refuses_missing_configuration_without_output(
    tmp_path: Path, *, dry_run: bool
) -> None:
    """Both maintenance modes refuse before creating store or report files."""
    arguments = command_arguments(tmp_path / "store.jsonl", tmp_path / "missing.toml")
    assert main(["run", *arguments, *(["--dry-run"] if dry_run else [])]) == 2, (
        "explicit maintenance policy is required"
    )
    assert not list(tmp_path.iterdir()), "refusal leaves no store or report output"
