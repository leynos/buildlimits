"""The metadata one sealed rewrite publishes, and the seal time it keeps.

The writer and the archiver both describe a sealed source through one document.
This module owns the two operations an in-place rewrite needs around that
document: reading the seal time it must preserve, and installing the document
that describes the bytes the rewrite published.
"""

import typing as typ

from buildlimits import outcome_segment_sidecar, outcome_segments
from buildlimits.outcome_store_documents import (
    SealedRows,
    sealed_metadata_document,
    write_metadata,
)
from buildlimits.utc_text import optional_utc_moment

if typ.TYPE_CHECKING:
    import datetime as dt

    from buildlimits.outcome_archive_context import ArchiveContext
    from buildlimits.outcome_archive_verify import ArchiveFacts

__all__ = ["sealed_at_of", "write_sealed_metadata"]


def write_sealed_metadata(
    context: ArchiveContext,
    sequence: int,
    facts: ArchiveFacts,
    *,
    sealed_at: dt.datetime | None = None,
) -> None:
    """Describe one rewritten sealed source and install its metadata durably.

    Parameters
    ----------
    context : ArchiveContext
        The run's layout, policy and moment.
    sequence : int
        The sealed sequence being described.
    facts : ArchiveFacts
        The verified facts of the published source.
    sealed_at : datetime | None
        The moment the source was first sealed, preserved across a rewrite, or
        None to record the run's own moment.
    """
    document = sealed_metadata_document(
        sequence=sequence,
        salt_id=facts.salt_id,
        rows=SealedRows(
            record_count=facts.record_count,
            first_observed_at=facts.first_observed_at,
            last_observed_at=facts.last_observed_at,
        ),
        sealed_at=context.now if sealed_at is None else sealed_at,
    )
    write_metadata(
        context.layout.sealed_dir / outcome_segments.sealed_meta_name(sequence),
        document,
    )


def sealed_at_of(context: ArchiveContext, sequence: int) -> dt.datetime | None:
    """Read the moment one sealed source was first sealed, when it is known.

    An in-place trim only drops expired or excess rows, so the source's age is
    not reset by the rewrite. A metadata document that cannot be read leaves
    the seal time unknown, and the caller records the run's own moment: there
    is no other verified source for the original seal time, so the rewrite
    time is the honest value.

    Parameters
    ----------
    context : ArchiveContext
        The run's layout and policy.
    sequence : int
        The sealed sequence whose metadata is read.

    Returns
    -------
    datetime | None
        The recorded seal time, or None when it cannot be trusted.
    """
    path = context.layout.sealed_dir / outcome_segments.sealed_meta_name(sequence)
    document = outcome_segment_sidecar.read_mapping(path)
    if document is None:
        return None
    try:
        return optional_utc_moment(
            document.get("sealed_at"),
            label="sealed_at",
            message="sealed_at must be text",
        )
    except TypeError, ValueError:
        return None
