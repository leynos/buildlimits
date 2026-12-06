"""The journal port's write-only failure boundary."""

import io

import pytest

from buildlimits import journal


class _RaisingStream(io.StringIO):
    """A text stream whose write fails with its injected error."""

    error: Exception = OSError("unused")

    def write(self, _text: str) -> int:
        """Raise the injected error instead of accepting the line."""
        raise self.error


def test_the_journal_port_discards_an_os_error() -> None:
    """A stream that refuses the write cannot abort the drain policy."""
    stream = _RaisingStream()
    stream.error = OSError("refused")

    assert journal.Journal(stream).write("cache recovery: stopping") is None, (
        "an unwritable stream is discarded"
    )


def test_the_journal_port_propagates_a_closed_stream_error() -> None:
    """A closed stream's ValueError still propagates unchanged."""
    stream = _RaisingStream()
    stream.error = ValueError("I/O operation on closed file")

    with pytest.raises(ValueError, match="closed file"):
        journal.Journal(stream).write("cache recovery: stopping")


def test_the_journal_port_keeps_the_supervisor_prefix() -> None:
    """A writable stream receives the prefixed line exactly once."""
    stream = io.StringIO()

    journal.Journal(stream).write("cache recovery: stopping")

    assert stream.getvalue() == (
        "build-limits-supervisor: cache recovery: stopping\n"
    ), "the adapter adds only the established supervisor prefix"
