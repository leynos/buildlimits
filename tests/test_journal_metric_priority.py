"""Each fault, recovery and archive record reaches journald at its priority."""

import typing as typ
from pathlib import Path

import pytest
from journal_fixtures import journal_fields, journal_receiver, priority_cases

from buildlimits import journal_native, journal_priority
from buildlimits.journal_native import MAX_DATAGRAM_BYTES, JournalSink
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import EVENTS

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


def _priority_sent(
    tmp_path: Path, event: str, fields: dict[str, object]
) -> dict[str, str]:
    """Send one record through the real sink and read the datagram back."""
    path = tmp_path / "journal.sock"
    with journal_receiver(path) as receiver:
        sink = JournalSink(path, identifier="build-limits-supervisor")
        try:
            assert Metrics(sink).emit(event, **fields), "the record was delivered"
            return journal_fields(receiver.recv(MAX_DATAGRAM_BYTES))
        finally:
            sink.close()


@pytest.mark.parametrize(
    ("event", "fields", "expected"),
    priority_cases(),
    ids=lambda value: value if isinstance(value, str) and len(value) > 1 else None,
)
def test_a_record_carries_the_priority_of_its_meaning(
    tmp_path: Path, event: str, fields: dict[str, object], expected: str
) -> None:
    """The existing record gains a PRIORITY, with no new line or identifier."""
    sent = _priority_sent(tmp_path, event, fields)
    assert sent["PRIORITY"] == expected, f"{event} {fields} -> {sent['PRIORITY']}"


def test_the_priority_never_changes_the_record_fields(
    tmp_path: Path, snapshot: SnapshotAssertion
) -> None:
    """A faulted record is exactly the datagram it was, plus its PRIORITY."""
    sent = _priority_sent(
        tmp_path, "cache_recovery", {"phase": "stopping", "recovery_exhaustions": 1}
    )
    assert sent == snapshot, "no field is dropped or added, and no value changes"


def test_a_trace_span_stays_at_info(tmp_path: Path) -> None:
    """Trace spans are not faults, whatever outcome they describe."""
    path = tmp_path / "journal.sock"
    with journal_receiver(path) as receiver:
        sink = JournalSink(path)
        try:
            sink.emit_trace({"BUILD_LIMITS_TRACE_OPERATION": "scope_placement"})
            sent = journal_fields(receiver.recv(MAX_DATAGRAM_BYTES))
        finally:
            sink.close()
    assert sent["PRIORITY"] == "6", "a span carries the routine priority"


def test_every_event_is_classified_so_a_new_one_forces_a_decision() -> None:
    """An event outside the table must be added to it, or declared routine."""
    classified = journal_priority.RULE_EVENTS | journal_priority.ROUTINE_EVENTS
    assert classified == EVENTS, "the priority table covers the whole vocabulary"
    assert not journal_priority.RULE_EVENTS & journal_priority.ROUTINE_EVENTS, (
        "an event is either ruled or routine, never both"
    )


def test_the_adapter_hands_the_policy_schema_names_and_integer_counters() -> None:
    """The prefix is stripped once, and a counter reaches the policy as an int."""
    event, fields = journal_native.policy_input({
        "BUILD_LIMITS_EVENT": "cache_recovery",
        "BUILD_LIMITS_PHASE": "quiescing",
        "BUILD_LIMITS_RECOVERY_ATTEMPTS": "2",
    })
    assert event == "cache_recovery", "the event is the bare name"
    assert fields == {"phase": "quiescing", "recovery_attempts": 2}, fields


@pytest.mark.parametrize(
    "counter",
    ["many", "\u00b2", "\u2460", "\u0663", "\uff11"],
    ids=[
        "word",
        "superscript-two",
        "circled-one",
        "arabic-indic-three",
        "fullwidth-one",
    ],
)
def test_a_malformed_counter_is_routine_rather_than_a_fault(counter: str) -> None:
    """A record the boundary would have dropped cannot raise or escalate.

    ``str.isdigit`` accepts superscripts that ``int`` refuses, and ``int``
    accepts decimal digits of other scripts that are not a plain count, so the
    adapter admits only the ASCII digits as a counter.
    """
    record = {
        "BUILD_LIMITS_EVENT": "cache_recovery",
        "BUILD_LIMITS_RECOVERY_EXHAUSTIONS": counter,
    }
    event, fields = journal_native.policy_input(record)
    assert fields["recovery_exhaustions"] is None, "not read as a count"
    priority = journal_priority.metric_priority(event, fields)
    assert priority is journal_priority.Priority.INFO, "treated as routine"


def test_an_oversized_counter_is_routine_rather_than_a_crash() -> None:
    """``int`` refuses more than 4300 digits, so the adapter bounds the text first."""
    record = {
        "BUILD_LIMITS_EVENT": "cache_recovery",
        "BUILD_LIMITS_RECOVERY_EXHAUSTIONS": "9" * 5000,
    }
    event, fields = journal_native.policy_input(record)
    assert fields["recovery_exhaustions"] is None, "too long to be a count"
    priority = journal_priority.metric_priority(event, fields)
    assert priority is journal_priority.Priority.INFO, "treated as routine"


def _documented_rows() -> set[tuple[str, str, str]]:
    """Read the users' guide's priority table as (event, state, priority)."""
    guide = Path(__file__).parents[1] / "docs" / "users-guide.md"
    rows = set()
    for line in guide.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 4:
            rows.add((cells[0].strip("`"), cells[1], cells[2]))
    return rows


def _condition(rule: journal_priority.Rule) -> str:
    """Word a rule's state as the users' guide's table does."""
    if rule.field is None:
        return "always"
    if rule.values is None:
        return f"`{rule.field}` > 0"
    return f"`{rule.field}` = " + ", ".join(f"`{v}`" for v in sorted(rule.values))


def test_the_users_guide_documents_every_rule() -> None:
    """The operator table and the code that writes priorities cannot drift."""
    documented = _documented_rows()
    for rule in journal_priority.RULES:
        row = (rule.event, _condition(rule), rule.priority.name.lower())
        assert row in documented, f"the users' guide lacks {row}"
