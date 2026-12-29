"""Explicit anchoring outcomes and immutable event-tail views."""

import dataclasses as dc
import os
import typing as typ
from pathlib import Path

import pytest
from kache_event_fixtures import _append, _event_line
from kache_label_fixtures import format_event_time, make_entry

from buildlimits.config import SupervisorConfig
from buildlimits.effects import Exit
from buildlimits.kache_events import AnchorOutcome, EventTail, RefreshResult
from buildlimits.kache_file import OSFileReader
from buildlimits.kache_join import AdmittedRequest, KacheEvent, resolve
from buildlimits.kache_labels import KacheLabels
from buildlimits.kache_request_ledger import RememberedRequest
from buildlimits.kache_values import OutputDirectory
from buildlimits.label_sources import label_source
from buildlimits.outcome_request_label import KacheEvidence

if typ.TYPE_CHECKING:
    from buildlimits.outcome_request_label import AnyEvidence
    from buildlimits.request_labels import LabelSource


def _write_hit_and_collect(
    source: LabelSource, group: str, now: list[float], log: Path
) -> AnyEvidence | None:
    """Append an in-window hit and collect after advancing the test clock.

    Returns
    -------
    AnyEvidence | None
        The group's result after one-second evidence and a two-second end.
    """
    _append(log, _event_line(ts=format_event_time(now[0] + 1.0)))
    now[0] += 2.0
    return source.take(group, Exit(code=0, signal=None))


class RecoveringReader(OSFileReader):
    """Model an unavailable anchor followed by a readable real event log."""

    def __init__(self) -> None:
        """Begin with the anchor inaccessible."""
        self.denied = True
        self.stat_calls = 0

    def stat(self, path: Path) -> os.stat_result:
        """Read metadata only after the test restores access.

        Returns
        -------
        os.stat_result
            The real log metadata after access is restored.
        """
        self.stat_calls += 1
        if self.denied:
            raise PermissionError("fixture anchor refusal")
        return path.stat()


def test_anchor_failure_is_an_explicit_outcome(tmp_path: Path) -> None:
    """An inaccessible anchor has a typed result for its owner to handle."""
    tail = EventTail(tmp_path / "events.jsonl", reader=RecoveringReader())
    outcome = tail.start()
    assert outcome is AnchorOutcome.UNAVAILABLE, "the failure is explicit"
    tail.record_read_error()
    assert tail.counts["read_errors"] == 1, "the consumer accounts once"


@pytest.mark.parametrize("field", ["counts", "offset", "is_caught_up", "last_gap"])
def test_tail_views_cannot_be_replaced(tmp_path: Path, field: str) -> None:
    """Only tail and cursor commands can replace their owned state."""
    tail = EventTail(tmp_path / "events.jsonl", reader=OSFileReader())
    with pytest.raises(AttributeError):
        setattr(tail, field, None)


def test_counter_view_cannot_be_mutated(tmp_path: Path) -> None:
    """A caller cannot alter cumulative evidence through the mapping view."""
    tail = EventTail(tmp_path / "events.jsonl", reader=OSFileReader())
    writable = typ.cast("dict[str, int]", tail.counts)
    with pytest.raises(TypeError):
        writable["events"] = 1
    assert tail.counts["events"] == 0, "the source record is unchanged"


def test_factory_ports_withhold_unknown_boundary_then_recover(tmp_path: Path) -> None:
    """An unavailable anchor never fails a build or licenses its first window."""
    reader = RecoveringReader()
    now = [100.0]
    source = label_source(
        SupervisorConfig(cache_mode="kache", kache_cache_dir=tmp_path),
        1,
        reader=reader,
        clock=lambda: now[0],
    )
    source.start()
    assert source.evidence["read_errors"] == 1, "startup failure was consumed once"
    argv = make_entry("g1", "/out/1", "fixture", "/work").request.argv
    source.compose_and_reserve(argv, {}, "g1", "/work")
    reader.denied = False
    log = tmp_path / "events.jsonl"
    first = _write_hit_and_collect(source, "g1", now, log)
    assert isinstance(first, KacheEvidence) and first.exit == "ok", (
        "the build stays successful"
    )
    assert first.verdict == "kache_evidence_missing", "the unknown boundary withholds"
    now[0] = 105.0
    source.compose_and_reserve(argv, {}, "g2", "/work")
    _append(log, _event_line(ts=format_event_time(106.0)))
    now[0] = 107.0
    second = source.take("g2", Exit(code=0, signal=None))
    assert isinstance(second, KacheEvidence) and second.verdict == "hit", (
        "a later safe window recovers"
    )
    assert source.evidence["read_errors"] == 1, "recovery adds no startup error"


def test_join_and_views_preserve_planned_collection(tmp_path: Path) -> None:
    """Queries leave input facts, counters and the admitted request collectable."""
    now = [100.0]
    log = tmp_path / "events.jsonl"
    reader = RecoveringReader()
    reader.denied = False
    clock_calls: list[float] = []

    def read_clock() -> float:
        """Record each requested clock sample.

        Returns
        -------
        float
            The controlled epoch sample.
        """
        clock_calls.append(now[0])
        return now[0]

    source = KacheLabels(log, reader=reader, clock=read_clock)
    source.start()
    argv = make_entry("g1", "/out/1", "fixture", "/work").request.argv
    source.compose_and_reserve(argv, {}, "g0", "/work")
    source.compose_and_reserve(argv, {}, "g1", "/work")
    first = _write_hit_and_collect(source, "g0", now, log)
    assert isinstance(first, KacheEvidence) and first.verdict == "kache_ambiguous", (
        "the shared event remains buffered while both writers are possible"
    )
    item = RememberedRequest(
        AdmittedRequest("g1", "fixture", OutputDirectory("/out/1"), 100.0, 103.0)
    )
    events = (KacheEvent("fixture", "hit", 101.0, ()),)
    reading = RefreshResult(True, False, float("-inf"))
    before = dc.asdict(item), dict(source.evidence), dict(source.fallbacks), events
    before_ports = reader.stat_calls, tuple(clock_calls)
    peer = AdmittedRequest(
        "g0", "fixture", OutputDirectory("/out/1"), 100.0, 102.0, is_awaiting=True
    )
    assert resolve(item.request, (peer,), events, 1.0).verdict == "kache_ambiguous", (
        "pure resolve retains the contested event"
    )
    assert source._join(item, reading, events).verdict == "kache_ambiguous", (
        "the coordinator query retains the same ownership uncertainty"
    )
    assert not source.is_windowed, "the capability query keeps event attribution"
    assert (
        dc.asdict(item),
        dict(source.evidence),
        dict(source.fallbacks),
        events,
    ) == before, "queries preserve their facts and counter views"
    assert (reader.stat_calls, tuple(clock_calls)) == before_ports, (
        "queries perform no filesystem or clock commands"
    )
    now[0] = 103.0
    evidence = source.take("g1", Exit(code=0, signal=None))
    assert evidence is not None and evidence.verdict == "kache_ambiguous", (
        "queries preserve the request, peer and unconsumed shared event"
    )
