"""Store format version 6 carries request labels and keeps history readable."""

import dataclasses as dc
import typing as typ

import pytest
from outcome_test_helpers import attributed_record

from buildlimits import outcome_record_format
from buildlimits.metrics_schema import OUTCOME_REASONS
from buildlimits.outcome_record_codec import decode_record_line
from buildlimits.outcome_record_encode import encode_line

if typ.TYPE_CHECKING:
    from buildlimits.outcome_vocabulary import CacheResult


def _request_row(outcome: CacheResult = "hit") -> outcome_record_format.OutcomeRecord:
    """Build a request-attributed row."""
    return dc.replace(
        attributed_record(outcome=outcome),
        outcome_attribution="request",
        outcome_reason="none",
    )


def test_the_store_format_is_version_seven_and_reads_version_six() -> None:
    """History written by the previous release stays readable."""
    assert outcome_record_format.FORMAT_VERSION == 7, (
        "kache reasons need a new store version"
    )
    assert {1, 2, 3, 4, 5, 6, 7} <= set(
        outcome_record_format.SUPPORTED_FORMAT_VERSIONS
    ), "every earlier version still loads"


def test_a_request_row_round_trips_through_the_store_codec() -> None:
    """The new attribution survives encode and decode unchanged."""
    row = _request_row("miss")

    decoded = decode_record_line(encode_line(row).encode("utf-8"))

    assert decoded == row, "the row is read back as written"


def test_an_older_document_cannot_hold_a_request_row() -> None:
    """A version 5 reader would call the row corrupt, so it is not written."""
    with pytest.raises(ValueError, match="attribution"):
        encode_line(_request_row(), version=5)


def test_a_version_five_row_with_a_window_attribution_still_decodes() -> None:
    """A pre-existing solo row beneath a version 5 header is unchanged."""
    row = dc.replace(attributed_record(), outcome_attribution="solo")
    line = encode_line(row, version=5)

    decoded = decode_record_line(line.encode("utf-8"), version=5)

    assert decoded == row, "version 5 history is readable"


def test_the_new_reasons_are_closed_vocabulary_members() -> None:
    """The reasons a request can be unknown for are part of the schema."""
    assert {"shim_unreported", "exit_unknown"} <= set(OUTCOME_REASONS), (
        "both are closed"
    )


def test_the_unattributed_request_row_round_trips() -> None:
    """An unknown request outcome is stored with its closed reason."""
    row = dc.replace(
        attributed_record(outcome="unattributed"),
        outcome_attribution="none",
        outcome_reason="shim_unreported",
    )

    decoded = decode_record_line(encode_line(row).encode("utf-8"))

    assert decoded == row, "the unknown outcome keeps its closed reason"


@pytest.mark.parametrize("reason", sorted(outcome_record_format.KACHE_REASONS))
def test_kache_reasons_require_version_seven(reason: str) -> None:
    """Older documents can still carry request outcomes but no kache reasons."""
    legacy = _request_row()
    assert (
        decode_record_line(encode_line(legacy, version=6).encode(), version=6) == legacy
    ), "readable history"
    row = dc.replace(
        attributed_record(outcome="unattributed"),
        outcome_attribution="none",
        outcome_reason=reason,
    )
    with pytest.raises(ValueError, match="kache reason"):
        encode_line(row, version=6)
    encoded = encode_line(row).encode()
    assert decode_record_line(encoded) == row, "current reader"
    assert decode_record_line(
        encoded, version=6
    ) == outcome_record_format.RecordFailure("corrupt"), "misdated row"
