"""Composing a byte allowance with the count and age rules.

The composition is arithmetic over a stream the caller already owns, so these
tests drive it in memory: no store, no file and no compression are needed to
prove what an allowance will cost.
"""

import datetime as dt
import io

from outcome_test_helpers import records_at
from segment_test_helpers import document as encode_document

from buildlimits.outcome_archive_allowance import composed_trim, measure_policy_drops
from buildlimits.outcome_archive_trim import Trim
from buildlimits.outcome_record_stream import LineStream

NOW = dt.datetime(2026, 11, 19, tzinfo=dt.UTC)


def test_composed_trim_measures_an_in_memory_stream() -> None:
    """The allowance arithmetic needs no file of its own."""
    source = encode_document(records_at(NOW, 2))
    trim = composed_trim(
        LineStream(io.BytesIO(source)),
        Trim(records=1, allowed_bytes=10**6, source_bytes=len(source)),
        is_compressed=False,
    )

    assert trim.policy_bytes == len(source.splitlines(keepends=True)[1]), (
        "the stream's first record is the one the count rule drops"
    )


def test_measurement_reports_no_drops_for_a_plain_document() -> None:
    """An untrimmed source reports neither drops nor a restored newline."""
    source = encode_document(records_at(NOW, 1))
    drops = measure_policy_drops(LineStream(io.BytesIO(source)), Trim())

    assert drops.dropped_bytes == 0, "no record is dropped"
    assert drops.tail_bytes == 0, "the document ends with a newline"
    assert drops.restored_newline_bytes == 0, "nothing is restored"


def test_a_compressed_byte_only_trim_skips_the_measurement_pass() -> None:
    """A compressed byte-only trim returns unchanged without reading."""
    source = encode_document(records_at(NOW, 2))
    raw = io.BytesIO(source)
    trim = Trim(allowed_bytes=10, source_bytes=len(source))

    composed = composed_trim(LineStream(raw), trim, is_compressed=True)

    assert composed is trim, "the trim is returned unchanged"
    assert composed.policy_bytes == 0, "no policy bytes are counted"
    assert raw.tell() == 0, "the source was never read"


def test_a_compressed_trim_with_an_age_rule_still_measures_its_drops() -> None:
    """A compressed source with an age rule still needs the pass."""
    source = encode_document(records_at(NOW, 2))
    raw = io.BytesIO(source)
    trim = Trim(
        before=NOW + dt.timedelta(days=1),
        allowed_bytes=10,
        source_bytes=len(source),
    )

    composed = composed_trim(LineStream(raw), trim, is_compressed=True)

    assert composed.policy_bytes > 0, "the age rule's drops are measured"
    assert raw.tell() > 0, "the source was read"
