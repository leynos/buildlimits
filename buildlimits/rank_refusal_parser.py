"""Parse compiler_shim refusal lines for rank_refusal_reporter.

The producer writes bounded newline-delimited reasons. The consumer counts
and delivers those reasons after this pure parser retains incomplete bytes.
"""


def parse_refusals(pending: bytes, data: bytes) -> tuple[bytes, tuple[str, ...]]:
    r"""Retain an incomplete record and classify every complete record.

    Parameters
    ----------
    pending : bytes
        The incomplete suffix that the previous call returned; empty on
        the first call.
    data : bytes
        The bytes consumed from the report since that call.

    Returns
    -------
    tuple[bytes, tuple[str, ...]]
        Remaining partial bytes and closed refusal reasons.

    Examples
    --------
    >>> parse_refusals(b"inv", b"alid\noth")
    (b'oth', ('invalid',))
    """
    lines = (pending + data).split(b"\n")
    tail = lines.pop()
    return tail, tuple("invalid" if line == b"invalid" else "other" for line in lines)
