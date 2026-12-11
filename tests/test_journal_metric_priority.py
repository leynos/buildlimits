"""Each fault, recovery and archive record reaches journald at its priority."""

from pathlib import Path

import pytest
from journal_fixtures import journal_fields, journal_receiver, priority_cases

from buildlimits import journal_priority
from buildlimits.journal_native import MAX_DATAGRAM_BYTES, JournalSink
from buildlimits.metrics import Metrics
from buildlimits.metrics_schema import EVENTS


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


def test_the_priority_never_changes_the_record_fields(tmp_path: Path) -> None:
    """A faulted record keeps exactly the fields it had before this change."""
    sent = _priority_sent(
        tmp_path, "cache_recovery", {"phase": "stopping", "recovery_exhaustions": 1}
    )
    journal_owned = {name for name in sent if not name.startswith("BUILD_LIMITS_")}
    assert journal_owned == {"MESSAGE", "PRIORITY", "SYSLOG_IDENTIFIER"}, (
        "no field is added beside the three the sink already wrote"
    )
    assert sent["BUILD_LIMITS_RECOVERY_EXHAUSTIONS"] == "1", "the fields are intact"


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


def test_a_malformed_counter_is_routine_rather_than_a_fault() -> None:
    """A record the boundary would have dropped cannot raise or escalate."""
    record = {
        "BUILD_LIMITS_EVENT": "cache_recovery",
        "BUILD_LIMITS_RECOVERY_EXHAUSTIONS": "many",
    }
    priority = journal_priority.metric_priority(record)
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
