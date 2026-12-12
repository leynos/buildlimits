"""A standard error whose reader has gone, for journal-failure tests."""

from unittest import mock


def broken_stream() -> mock.Mock:
    """Build a stream that refuses every write and flush, as a closed pipe does.

    Returns
    -------
    unittest.mock.Mock
        A stand-in for ``sys.stderr`` whose reader has gone.
    """
    refusal = BrokenPipeError(32, "Broken pipe")
    return mock.Mock(
        write=mock.Mock(side_effect=refusal), flush=mock.Mock(side_effect=refusal)
    )
