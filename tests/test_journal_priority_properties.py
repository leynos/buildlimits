"""Invariants of the priority table over every record it can be asked about.

The example tables pin each documented state. These properties pin what must
hold whatever the record is: the most severe matching rule wins, extra fields
never lower a record's severity, a counter at zero or one that is not a plain
number never escalates, and an event no rule names is routine.
"""

import io
import os
import tempfile

import hypothesis as hp
import hypothesis.strategies as st

from buildlimits import journal_priority
from buildlimits.journal_priority import RULES, Priority
from buildlimits.journal_stream import JOURNAL_STREAM_VARIABLE, line_prefix
from buildlimits.metric_priority import metric_facts
from buildlimits.metrics_schema import COUNTERS, MAX_COUNTER

EVENTS = sorted({rule.event for rule in RULES})
FIELDS = sorted({rule.field for rule in RULES if rule.field is not None})
TOKENS = sorted({v for rule in RULES for v in (rule.values or ())})
# Counters reach the policy as integers, or ``None`` when the adapter could not
# read the producer's text as a count; the text itself never gets this far.
VALUES = st.one_of(
    st.sampled_from(TOKENS),
    st.integers(min_value=-2, max_value=5),
    st.sampled_from([99, 100, 101, 200]),
    st.sampled_from(["many", "", "1.5"]),
    st.none(),
)
FIELD_SETS = st.dictionaries(st.sampled_from(FIELDS), VALUES, max_size=len(FIELDS))


def _oracle(event: str, fields: journal_priority.Fields) -> Priority:
    """State the rule: the most severe matching rule, or info."""
    matched = [
        rule.priority
        for rule in RULES
        if event == rule.event and _field_matches(rule, fields)
    ]
    return min(matched, default=Priority.INFO)


def _field_matches(
    rule: journal_priority.Rule, fields: journal_priority.Fields
) -> bool:
    """Say whether a rule's field condition holds, written independently."""
    value = fields.get(rule.field) if rule.field is not None else None
    if rule.field is None:
        return True
    if rule.values is not None:
        return isinstance(value, str) and value in rule.values
    if type(value) is not int:
        return False
    step = rule.every or 1
    return value > 0 and (value == 1 or value % step == 0)


@hp.given(st.sampled_from(EVENTS), FIELD_SETS)
def test_the_most_severe_matching_rule_wins(
    event: str, fields: journal_priority.Fields
) -> None:
    """The priority is the minimum over matching rules, never an average."""
    chosen = journal_priority.metric_priority(event, fields)
    assert chosen is _oracle(event, fields), (event, fields)


@hp.given(st.sampled_from(EVENTS), FIELD_SETS, st.sampled_from(FIELDS), VALUES)
def test_an_extra_field_never_lowers_the_severity(
    event: str, fields: journal_priority.Fields, field: str, value: int | str | None
) -> None:
    """Adding a field can match more rules, so severity never falls."""
    # A replaced field may remove a match, so only a field absent before counts.
    hp.assume(field not in fields)
    before = journal_priority.metric_priority(event, fields)
    after = journal_priority.metric_priority(event, {**fields, field: value})
    assert after <= before, (before, after)


@hp.given(st.text(min_size=1, max_size=20).filter(lambda name: name not in EVENTS))
def test_an_unruled_event_is_routine(event: str) -> None:
    """An event no rule names is written at info."""
    priority = journal_priority.metric_priority(event, {"phase": "quiescing"})
    assert priority is Priority.INFO, event


@hp.given(st.sampled_from(list(Priority)))
def test_a_prefix_appears_only_on_the_journal_stream(priority: Priority) -> None:
    """The ``<N>`` prefix is the priority number, only off info, only on the journal."""
    assert not line_prefix(priority, io.StringIO(), {}), "not the journal stream"
    with tempfile.TemporaryFile("w") as stream:
        status = os.fstat(stream.fileno())
        environ = {JOURNAL_STREAM_VARIABLE: f"{status.st_dev}:{status.st_ino}"}
        expected = "" if priority is Priority.INFO else f"<{int(priority)}>"
        assert line_prefix(priority, stream, environ) == expected, priority


# Digits of every script, signs, separators and runs far past int()'s limit.
COUNTER_TEXT = st.one_of(
    st.text(max_size=40),
    st.text(alphabet="0123456789\u00b2\u0663\uff11_+- .", max_size=40),
    st.integers(min_value=0).map(str),
    st.integers(min_value=4290, max_value=4400).map(lambda width: "9" * width),
)


@hp.given(st.sampled_from(sorted(COUNTERS)), COUNTER_TEXT)
def test_the_adapter_reads_any_counter_text_as_a_count_or_nothing(
    counter: str, text: str
) -> None:
    """Whatever the producer wrote, the adapter returns an integer or ``None``."""
    fields = metric_facts({counter: text})
    value = fields[counter]
    is_count = text.isascii() and text.isdigit() and len(text) <= len(str(MAX_COUNTER))
    assert value == (int(text) if is_count else None), (text, value)


@hp.given(st.text(max_size=60))
def test_any_stream_variable_yields_a_well_formed_prefix(variable: str) -> None:
    """A malformed ``JOURNAL_STREAM`` never raises and never shows a prefix."""
    with tempfile.TemporaryFile("w") as stream:
        prefix = line_prefix(
            Priority.WARNING, stream, {JOURNAL_STREAM_VARIABLE: variable}
        )
    assert prefix in {"", f"<{int(Priority.WARNING)}>"}, (variable, prefix)
