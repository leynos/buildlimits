"""Properties of the byte allowance a plain or compressed rewrite composes.

The allowance is compared with the document the writing pass will emit, not
with the bytes on disk. These properties generate row counts, caps, allowances
and torn tails, then write the archive the composition asks for and check the
written document against the allowance and the rows the policy keeps.
"""

import dataclasses as dc
import datetime as dt
import io
import lzma

from hypothesis import given, settings
from hypothesis import strategies as st
from outcome_test_helpers import records_at
from segment_test_helpers import document

from buildlimits.outcome_archive_allowance import composed_trim, measure_policy_drops
from buildlimits.outcome_archive_trim import Trim
from buildlimits.outcome_archive_verify import write_archive
from buildlimits.outcome_record_stream import LineStream

NOW = dt.datetime(2026, 11, 19, tzinfo=dt.UTC)

_ROWS = st.integers(min_value=0, max_value=6)
_CAP = st.integers(min_value=0, max_value=6)
_ALLOWANCE = st.integers(min_value=0, max_value=4_000)
_TAIL = st.sampled_from(["terminated", "unterminated", "fragment"])
_SETTINGS = settings(deadline=None)


def _source(rows: int, tail: str) -> bytes:
    """Build one document with the requested final-row state.

    Returns
    -------
    bytes
        A terminated document, one whose final newline is missing but whose
        final row decodes, or one ending in an undecodable fragment.
    """
    source = document(records_at(NOW, rows))
    if tail == "unterminated" and rows:
        return source[:-1]
    if tail == "fragment":
        return source + b'{"torn'
    return source


def _write(source: bytes, trim: Trim) -> bytes:
    """Compress ``source`` with one trim and return the decompressed result.

    Returns
    -------
    bytes
        The document the archive holds.
    """
    sink = io.BytesIO()
    write_archive(LineStream(io.BytesIO(source)), sink, preset=0, trim=trim)
    return lzma.decompress(sink.getvalue())


@_SETTINGS
@given(rows=_ROWS, cap=_CAP, allowance=_ALLOWANCE, tail=_TAIL)
def test_a_composed_allowance_keeps_a_suffix_within_its_bound(
    rows: int, cap: int, allowance: int, tail: str
) -> None:
    """The written document fits the allowance and keeps the longest suffix.

    An undecodable fragment is dropped by the reader, so it must not be
    counted against the allowance; an unterminated final row is terminated by
    the writer, so its restored newline must be. The archive is exactly a
    suffix of the policy-kept rows, and the next-older row would not fit, so
    an allowance that drops a fitting row fails here rather than passing on
    size alone.
    """
    source = _source(rows, tail)
    trim = Trim(records=cap, allowed_bytes=allowance, source_bytes=len(source))

    composed = composed_trim(LineStream(io.BytesIO(source)), trim, is_compressed=False)
    archived = _write(source, composed)
    kept = records_at(NOW, rows)[cap:]
    suffixes = [document(kept[start:]) for start in range(len(kept) + 1)]

    assert len(archived) <= allowance or archived == document(()), (
        "the written document fits the allowance, or only its header does"
    )
    assert archived in suffixes, "the archive keeps a suffix of the policy rows"
    start = suffixes.index(archived)
    if start:
        assert len(suffixes[start - 1]) > allowance, (
            "the next-older row did not fit, so dropping it was necessary"
        )


@_SETTINGS
@given(rows=st.integers(min_value=1, max_value=6), cap=_CAP, tail=_TAIL)
def test_an_allowance_for_the_normalized_document_keeps_every_policy_row(
    rows: int, cap: int, tail: str
) -> None:
    """Exact fit keeps every row the count rule retains, in every tail state."""
    source = _source(rows, tail)
    trim = Trim(records=cap, allowed_bytes=10**9, source_bytes=len(source))
    composed = composed_trim(LineStream(io.BytesIO(source)), trim, is_compressed=False)
    drops = measure_policy_drops(LineStream(io.BytesIO(source)), trim)
    exact = dc.replace(
        composed, allowed_bytes=composed.source_bytes - drops.dropped_bytes
    )

    archived = _write(source, exact)

    assert archived == document(records_at(NOW, rows)[cap:]), (
        "every policy-kept row survives an exact fit, and no fragment does"
    )
