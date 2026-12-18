"""Decide a metric record's journal priority from the emitter's own fields.

The emitter holds each record as an event and bounded fields by their schema
names, before anything is serialized. This module reads those, turns counter
text into integers, and asks the pure table in
:mod:`buildlimits.journal_priority` for the priority, so the transport only
writes the priority it is handed and never reads a ``BUILD_LIMITS_*`` key.
"""

import typing as typ

from buildlimits.journal_priority import Fields, Priority, metric_priority
from buildlimits.metrics_schema import COUNTERS, MAX_COUNTER

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# The schema caps every counter at MAX_COUNTER, so a longer run of digits is not
# one; bounding it first also keeps int() clear of its 4300-digit limit.
_MAX_COUNTER_DIGITS = len(str(MAX_COUNTER))


def metric_facts(fields: cabc.Mapping[str, str]) -> Fields:
    """Translate bounded field text into the policy's names and types.

    A counter is an ``int`` when its text is plain ASCII digits within the
    schema's counter width and ``None`` otherwise. ``str.isdigit`` would admit
    superscripts that ``int`` refuses, and ``int`` refuses a run of more than
    4300 digits, so neither can raise here. The policy never parses text.

    Parameters
    ----------
    fields : Mapping[str, str]
        Each bounded field by its unprefixed lower-case schema name.

    Returns
    -------
    Mapping[str, int | str | None]
        The same fields, with counters as integers or ``None``.

    Examples
    --------
    >>> dict(metric_facts({"failures": "2", "phase": "quiescing"}))
    {'failures': 2, 'phase': 'quiescing'}
    """
    facts: dict[str, int | str | None] = {}
    for name, value in fields.items():
        if name not in COUNTERS:
            facts[name] = value
        elif (
            value.isascii() and value.isdigit() and len(value) <= _MAX_COUNTER_DIGITS
        ):
            facts[name] = int(value)
        else:
            facts[name] = None
    return facts


def record_priority(event: str, fields: cabc.Mapping[str, str]) -> Priority:
    """Choose the priority of one event and its bounded fields.

    Parameters
    ----------
    event : str
        The metric event name.
    fields : Mapping[str, str]
        Each bounded field by its unprefixed schema name.

    Returns
    -------
    Priority
        What :func:`buildlimits.journal_priority.metric_priority` decides.

    Examples
    --------
    >>> record_priority("internal_error", {}).name
    'ERR'
    """
    return metric_priority(event, metric_facts(fields))
