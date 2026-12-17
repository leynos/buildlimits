"""Invariants of the priority table over every record it can be asked about.

The example tables pin each documented state. These properties pin what must
hold whatever the record is: the most severe matching rule wins, extra fields
never lower a record's severity, a counter at zero or one that is not a plain
number never escalates, and an event no rule names is routine.
"""

import io
import os
import re
import tempfile

import hypothesis as hp
import hypothesis.strategies as st

from buildlimits import journal_priority
from buildlimits.journal_priority import RULES, Priority
from buildlimits.journal_stream import JOURNAL_STREAM_VARIABLE, line_prefix

PREFIX = "BUILD_LIMITS_"
EVENTS = sorted({rule.event for rule in RULES})
FIELDS = sorted({rule.field for rule in RULES if rule.field is not None})
TOKENS = sorted({v for rule in RULES for v in (rule.values or ())})
VALUES = st.one_of(
    st.sampled_from(TOKENS),
    st.integers(min_value=-2, max_value=5).map(str),
    st.sampled_from(["many", "", "1.5", "0x1", " 1"]),
    # Digits that ``str.isdigit`` accepts but are not a plain count: ``int``
    # refuses the superscript and reads the others as numbers.
    st.sampled_from(["\u00b2", "\u2460", "\u0663", "\uff11"]),
)
RECORDS = st.builds(
    lambda event, fields: {
        f"{PREFIX}EVENT": event,
        **{f"{PREFIX}{name.upper()}": value for name, value in fields.items()},
    },
    st.sampled_from(EVENTS),
    st.dictionaries(st.sampled_from(FIELDS), VALUES, max_size=len(FIELDS)),
)


def _oracle(record: dict[str, str]) -> Priority:
    """State the rule: the most severe matching rule, or info."""
    matched = [
        rule.priority
        for rule in RULES
        if record[f"{PREFIX}EVENT"] == rule.event and _field_matches(rule, record)
    ]
    return min(matched, default=Priority.INFO)


def _field_matches(rule: journal_priority.Rule, record: dict[str, str]) -> bool:
    """Say whether a rule's field condition holds, written independently."""
    if rule.field is not None:
        value = record.get(PREFIX + rule.field.upper(), "")
        if rule.values is not None:
            return value in rule.values
        return re.fullmatch(r"[0-9]+", value) is not None and int(value) > 0
    return True


@hp.given(RECORDS)
def test_the_most_severe_matching_rule_wins(record: dict[str, str]) -> None:
    """The priority is the minimum over matching rules, never an average."""
    assert journal_priority.metric_priority(record) is _oracle(record), record


@hp.given(RECORDS, st.sampled_from(FIELDS), VALUES)
def test_an_extra_field_never_lowers_the_severity(
    record: dict[str, str], field: str, value: str
) -> None:
    """Adding a field can match more rules, so severity never falls."""
    # A replaced field may remove a match, so only a field absent before counts.
    hp.assume(f"{PREFIX}{field.upper()}" not in record)
    before = journal_priority.metric_priority(record)
    after = journal_priority.metric_priority({
        **record,
        f"{PREFIX}{field.upper()}": value,
    })
    assert after <= before, (before, after)


@hp.given(st.text(min_size=1, max_size=20).filter(lambda name: name not in EVENTS))
def test_an_unruled_event_is_routine(event: str) -> None:
    """A record of an event no rule names is written at info."""
    record = {f"{PREFIX}EVENT": event, f"{PREFIX}PHASE": "quiescing"}
    assert journal_priority.metric_priority(record) is Priority.INFO, event


@hp.given(st.sampled_from(list(Priority)))
def test_a_prefix_appears_only_on_the_journal_stream(priority: Priority) -> None:
    """The ``<N>`` prefix is the priority number, only off info, only on the journal."""
    assert not line_prefix(priority, io.StringIO(), {}), "not the journal stream"
    with tempfile.TemporaryFile("w") as stream:
        status = os.fstat(stream.fileno())
        environ = {JOURNAL_STREAM_VARIABLE: f"{status.st_dev}:{status.st_ino}"}
        expected = "" if priority is Priority.INFO else f"<{int(priority)}>"
        assert line_prefix(priority, stream, environ) == expected, priority
