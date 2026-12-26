"""A request attribution is a version 6 fact; older headers cannot carry it."""

import dataclasses as dc
import datetime as dt
import json

import hypothesis as hp
import hypothesis.strategies as st
import pytest
from outcome_test_helpers import outcome_module
from test_outcome_records import _fixture

from buildlimits import outcome_record_format
from buildlimits.outcome_record_codec import decode_header_line
from buildlimits.outcome_record_encode import encode_line
from buildlimits.outcome_record_format import REQUEST_ATTRIBUTION_VERSION

# Version 5 and 6 share one row shape, so the header alone dates the row.
_SHAPE_SHARED = (5, 6)


def _document(version: int, attribution: str | None) -> str:
    """Build a header and one outcome row stating ``attribution``."""
    _, _, lines = _fixture()
    row = json.loads(lines[1])
    row["outcome_attribution"] = attribution
    header = json.loads(lines[0])
    header["version"] = version
    return "\n".join(json.dumps(part, separators=(",", ":")) for part in (header, row))


@pytest.mark.parametrize("version", _SHAPE_SHARED)
def test_the_reader_applies_the_writers_attribution_rule(version: int) -> None:
    """Version 5 refuses ``request``; version 6 accepts it, as the encoder does."""
    records = outcome_module("outcome_records")
    result = records.decode_lines(_document(version, "request") + "\n")
    if version < REQUEST_ATTRIBUTION_VERSION:
        assert isinstance(result, records.RecordFailure), "version 5 cannot say request"
        assert result.reason == "corrupt", "a misdated row is corrupt, not skipped"
    else:
        assert not isinstance(result, records.RecordFailure), "version 6 may say it"
        assert result.records[0].outcome_attribution == "request", "kept as written"


@hp.given(
    st.sampled_from(_SHAPE_SHARED),
    st.sampled_from([None, "window", "request"]),
)
def test_decoder_and_encoder_agree_on_which_versions_state_request(
    version: int, attribution: str | None
) -> None:
    """A row the encoder would refuse for a version is one the decoder refuses."""
    records = outcome_module("outcome_records")
    _, _, lines = _fixture()
    base = records.decode_lines("\n".join(lines[:2]) + "\n").records[0]
    stated = dc.replace(base, outcome_attribution=attribution)
    try:
        records.encode_line(stated, version=version)
        is_writable = True
    except ValueError:
        is_writable = False
    result = records.decode_lines(_document(version, attribution) + "\n")
    assert isinstance(result, records.RecordFailure) != is_writable, (
        "the reader accepts exactly what the writer may write"
    )


def test_a_version_six_reader_rejects_the_new_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader with the previous vocabulary rejects the header before rows."""
    header = encode_line(
        outcome_record_format.StoreHeader("s", dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    )
    monkeypatch.setattr(
        outcome_record_format, "SUPPORTED_FORMAT_VERSIONS", frozenset(range(1, 7))
    )
    assert decode_header_line(header.encode()) == outcome_record_format.RecordFailure(
        "version_mismatch"
    ), "incompatible store"
