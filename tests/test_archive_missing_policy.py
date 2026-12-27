"""Preserve read-only archive access while explicit maintenance policy is absent.

The store fixture contains a valid sealed segment. Inspection computes its plan
without loading a deployment configuration.
"""

import datetime as dt
from pathlib import Path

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
