"""Generated operation histories for the bounded kache event tail."""

import tempfile
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st
from kache_event_fixtures import _append, _event_line

from buildlimits.kache_events import EventTail, TailLimits
from buildlimits.kache_file import OSFileReader


class _GeneratedTail:
    """Drive EventTail through generated file and buffer transitions."""

    def __init__(self, path: Path) -> None:
        """Create a tail with small limits that make bounds observable."""
        self.log = path / "events.jsonl"
        self.log.touch()
        self.max_read = 256
        self.max_events = 3
        self.tail = EventTail(
            self.log,
            reader=OSFileReader(),
            limits=TailLimits(
                max_read=self.max_read, max_events=self.max_events, max_line=128
            ),
        )
        self.tail.start()
        self.claimed = 0
        self.next_key = 0
        self.pending = b""

    def read_once(self) -> None:
        """Refresh once and check byte and buffer bounds."""
        before = self.tail.offset
        previous_resyncs = self.tail.counts["resyncs"]
        self.tail.refresh_events(seen_at=float(self.next_key))
        if self.tail.counts["resyncs"] != previous_resyncs:
            assert self.tail.offset <= self.max_read, "a resync reads one byte batch"
        else:
            assert 0 <= self.tail.offset - before <= self.max_read, (
                "one refresh stays byte-bounded"
            )
        assert len(self.tail.events) <= self.max_events, "the buffer stays bounded"

    def append_valid(self) -> None:
        """Append one event with a unique key."""
        _append(self.log, _event_line(cache_key=f"key-{self.next_key}"))
        self.next_key += 1

    def finish_partial(self) -> None:
        """Complete a pending event unless another operation discarded it."""
        if self.pending:
            before = self.tail.counts["events"]
            with self.log.open("ab") as handle:
                handle.write(self.pending)
            self.pending = b""
            self.read_once()
            assert self.tail.counts["events"] == before + 1, (
                "completing a partial line recovers exactly one event"
            )

    def check_accounting(self) -> None:
        """Check every parsed event has one buffered or terminal state."""
        assert self.tail.counts["events"] == (
            self.tail.counts["overflow"]
            + self.tail.counts["unclaimed"]
            + self.claimed
            + len(self.tail.events)
        ), "each parsed event has exactly one terminal or buffered state"

    def seed(self) -> None:
        """Fill the bounded buffer before generated operations begin."""
        for _ in range(4):
            self.append_valid()
        self.read_once()
        while not self.tail.is_caught_up:
            self.read_once()
        assert self.tail.counts["overflow"] > 0, "the buffer bound is exercised"
        self.apply("read")

    def start_partial(self) -> None:
        """Append half a line and prove it is not counted as an event."""
        line = _event_line(cache_key=f"key-{self.next_key}").encode()
        self.next_key += 1
        self.pending = line[len(line) // 2 :]
        before = self.tail.counts["events"]
        with self.log.open("ab") as handle:
            handle.write(line[: len(line) // 2])
        self.read_once()
        assert self.tail.counts["events"] == before, "a partial line is not an event"

    def add_malformed(self) -> None:
        """Append a malformed record and account for it."""
        before = self.tail.counts["malformed"]
        _append(self.log, "not json\n")
        self.read_once()
        assert self.tail.counts["malformed"] == before + 1, (
            "malformed input is counted and skipped"
        )

    def add_overlong(self) -> None:
        """Skip an overlong line, then preserve its following valid event."""
        before_malformed = self.tail.counts["malformed"]
        before_events = self.tail.counts["events"]
        _append(
            self.log,
            "x" * 140 + "\n",
            _event_line(cache_key=f"key-{self.next_key}"),
        )
        self.next_key += 1
        self.read_once()
        assert self.tail.counts["malformed"] == before_malformed + 1, (
            "the overlong record is counted once"
        )
        assert self.tail.counts["events"] == before_events + 1, (
            "a valid record after the overlong line is still read"
        )

    def truncate(self) -> None:
        """Reset the log and recover a valid event after truncation."""
        self.pending = b""
        self.log.write_bytes(b"")
        previous = self.tail.counts["resyncs"]
        self.read_once()
        assert self.tail.counts["resyncs"] == previous + 1, (
            "truncation resets the byte cursor"
        )
        before = self.tail.counts["events"]
        self.append_valid()
        self.read_once()
        assert self.tail.counts["events"] == before + 1, (
            "a valid event is read after truncation"
        )

    def rotate(self) -> None:
        """Replace the log inode and recover a valid event after rotation."""
        self.pending = b""
        rotated = self.log.with_name(f"events.jsonl.{self.next_key}")
        self.log.replace(rotated)
        previous = self.tail.counts["resyncs"]
        before = self.tail.counts["events"]
        self.append_valid()
        self.read_once()
        assert self.tail.counts["resyncs"] == previous + 1, (
            "rotation follows the replacement inode"
        )
        assert self.tail.counts["events"] == before + 1, (
            "a valid event is read after rotation"
        )

    def apply(self, operation: str) -> None:
        """Apply one generated operation through the public tail surface."""
        if operation in {"malformed", "overlong"}:
            self.finish_partial()
        actions = {
            "malformed": self.add_malformed,
            "overlong": self.add_overlong,
            "truncate": self.truncate,
            "rotate": self.rotate,
            "claim": self.claim_one,
            "prune": self.prune,
            "read": self.read_once,
            "partial_start": self.start_partial,
            "partial_finish": self.finish_partial,
        }
        actions[operation]()
        self.check_accounting()

    def claim_one(self) -> None:
        """Claim one buffered event when one is available."""
        if self.tail.events:
            self.tail.claim((self.tail.events[0],))
            self.claimed += 1

    def prune(self) -> None:
        """Prune every buffered event as expired and unclaimed."""
        self.tail.prune_before(float("inf"))


@given(
    order=st.permutations((
        "malformed",
        "overlong",
        "truncate",
        "rotate",
        "claim",
        "prune",
        "read",
    )),
    interleaving=st.lists(st.sampled_from(("read", "claim", "prune")), max_size=4),
    split=st.integers(min_value=0, max_value=6),
)
def test_generated_tail_interleavings_preserve_bounds_and_accounting(
    order: tuple[str, ...], interleaving: list[str], split: int
) -> None:
    """Generated file changes and reads preserve tail bounds and accounting."""
    with tempfile.TemporaryDirectory() as directory:
        scenario = _GeneratedTail(Path(directory))
        scenario.seed()
        operations = [*order]
        operations[split:split] = ["partial_start", *interleaving, "partial_finish"]
        for operation in operations:
            scenario.apply(operation)
        scenario.finish_partial()
        while not scenario.tail.is_caught_up:
            scenario.read_once()
        scenario.apply("read")
