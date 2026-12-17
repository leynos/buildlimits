"""A standard error whose reader has gone, for journal-failure tests."""

import io
from unittest import mock


def broken_stream() -> mock.Mock:
    """Build a stream that refuses every write and flush, as a closed pipe does.

    Returns
    -------
    unittest.mock.Mock
        A stand-in for ``sys.stderr`` whose reader has gone. It has no file
        descriptor, as an in-memory or detached stream has, so ``fileno``
        raises what such a stream raises instead of returning a ``Mock`` that
        ``os.fstat`` cannot read.
    """
    refusal = BrokenPipeError(32, "Broken pipe")
    return mock.Mock(
        write=mock.Mock(side_effect=refusal),
        flush=mock.Mock(side_effect=refusal),
        fileno=mock.Mock(side_effect=io.UnsupportedOperation("fileno")),
    )
