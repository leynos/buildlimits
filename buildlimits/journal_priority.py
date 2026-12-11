"""Map each supervisor fault, recovery and archive state to a syslog priority.

Operators look for trouble with ``journalctl -p warning``, so a fault that is
written at the default priority is invisible to the first check they make.
This module is the single table that says which state is written at which
priority. Two outputs consult it: the native metric records
(:func:`metric_priority`, which becomes journald's ``PRIORITY`` field) and the
diagnostic lines the supervisor writes to standard error
(:func:`line_prefix`, which becomes a leading ``<N>`` that systemd parses when
standard error is its journal stream).

Priorities annotate records that already exist: they add no line and no field,
so the identifier-free vocabularies of ADR 013 are untouched. The table is
also documented for operators in the users' guide; a test ties the two.
"""

import dataclasses as dc
import enum
import os
import typing as typ

from buildlimits.journal_stream import JournalStream, journal_stream

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class Priority(enum.IntEnum):
    """The syslog priorities the supervisor writes.

    Attributes
    ----------
    ERR
        An operator must act: recovery gave up, work could not be placed, or
        the outcome store cannot be written.
    WARNING
        A fault or a recovery opened; the system is compensating.
    NOTICE
        A fault cleared or a recovery completed.
    INFO
        Routine work, and the default for every state the table does not name.
    DEBUG
        Routine lines an operator asked for with ``BUILD_LIMITS_ROUTINE_LINES``.
    """

    ERR = 3
    WARNING = 4
    NOTICE = 5
    INFO = 6
    DEBUG = 7


@dc.dataclass(frozen=True, slots=True)
class Rule:
    """One state of one event and the priority it is written at.

    Parameters
    ----------
    event : str
        The metric event the rule applies to.
    priority : Priority
        The priority written when the rule matches.
    field : str | None
        The unprefixed field that decides the match; ``None`` matches every
        record of the event.
    values : frozenset[str] | None
        The tokens that match; ``None`` matches a counter above zero.

    Examples
    --------
    >>> Rule("health_changed", Priority.WARNING, "health", frozenset({"x"})).event
    'health_changed'
    """

    event: str
    priority: Priority
    field: str | None = None
    values: frozenset[str] | None = None


def _tokens(*values: str) -> frozenset[str]:
    """Collect the tokens of one rule.

    Returns
    -------
    frozenset[str]
        The tokens, unordered.
    """
    return frozenset(values)


RULES: tuple[Rule, ...] = (
    # Recovery transaction: opening and retrying are warnings; abandoning one
    # needs an operator.
    Rule("cache_recovery", Priority.ERR, "recovery_exhaustions"),
    Rule("cache_recovery", Priority.ERR, "recovery_failures"),
    Rule("cache_recovery", Priority.WARNING, "recovery_stale_openings"),
    Rule("cache_recovery", Priority.WARNING, "recovery_roots_deadline_stops"),
    Rule("cache_recovery", Priority.WARNING, "recovery_attempts"),
    Rule("cache_recovery", Priority.WARNING, "phase", _tokens("quiescing")),
    Rule("cache_recovery", Priority.NOTICE, "recovery_completions"),
    # Drain: a fault opened, then cleared.
    Rule("drain_progress", Priority.WARNING, "drain_state", _tokens("failed")),
    Rule("drain_progress", Priority.NOTICE, "drain_state", _tokens("recovered")),
    Rule("server_drain_released", Priority.NOTICE),
    # Admission and the control loop.
    Rule("health_changed", Priority.WARNING, "health", _tokens("unhealthy")),
    Rule("cache_reachability", Priority.WARNING, "reachable", _tokens("0")),
    Rule("pool_failure", Priority.WARNING),
    Rule("oom_rank_failure", Priority.WARNING),
    Rule("internal_error", Priority.ERR),
    Rule("accept_pressure", Priority.WARNING, "accept_state", _tokens("paused")),
    Rule("accept_pressure", Priority.ERR, "accept_state", _tokens("resume_failed")),
    Rule("request_finished", Priority.ERR, "reason", _tokens("launch_failed")),
    Rule(
        "cache_quiesce",
        Priority.WARNING,
        "quiesce_outcome",
        _tokens("refused", "timed_out"),
    ),
    # The outcome store: an unwritable store is an error.
    Rule(
        "outcome_store",
        Priority.ERR,
        "store_reason",
        _tokens("save_failed", "seal_failed", "unreadable", "corrupt"),
    ),
    Rule(
        "outcome_store",
        Priority.WARNING,
        "store_reason",
        _tokens(
            "archive_backlog", "version_mismatch", "salt_unavailable", "clock_skew"
        ),
    ),
    # The nightly archive and retention runs. A run's status says whether the
    # run failed; its reason also names a maintenance fault beside a good run.
    *(
        rule
        for event in ("archive_run", "retention_run")
        for rule in (
            Rule(
                event,
                Priority.WARNING,
                "archive_status",
                _tokens("failed", "corrupt", "unsettled", "no_headroom"),
            ),
            Rule(
                event,
                Priority.WARNING,
                "archive_reason",
                _tokens(
                    "unreadable",
                    "state_write_failed",
                    "clock_baseline_failed",
                    "marker_cleanup_failed",
                ),
            ),
        )
    ),
)

# Events that describe healthy or merely informational work. Naming them keeps
# the vocabulary exhaustive: a new event is either ruled above or declared
# routine here, never silently defaulted.
ROUTINE_EVENTS = frozenset({
    "supervisor_started",
    "supervisor_stopped",
    "request_queued",
    "request_admitted",
    "gauges",
    "cache_load_unknown",
    "adapter_finished",
    "cache_outcome",
    "outcome_reading",
    "outcome_offers",
})
RULE_EVENTS = frozenset(rule.event for rule in RULES)


def _matches(rule: Rule, record: cabc.Mapping[str, str]) -> bool:
    """Report whether a validated record is in a rule's state.

    Returns
    -------
    bool
        True when the record is of the rule's event and carries its state. A
        counter that is not a plain non-negative integer never matches, so a
        malformed field cannot raise or escalate a record.

    Examples
    --------
    >>> rule = Rule("health_changed", Priority.WARNING, "health", frozenset({"x"}))
    >>> record = {"BUILD_LIMITS_EVENT": "health_changed", "BUILD_LIMITS_HEALTH": "x"}
    >>> _matches(rule, record)
    True
    """
    if record.get("BUILD_LIMITS_EVENT") != rule.event:
        return False
    if rule.field is None:
        return True
    value = record.get(f"BUILD_LIMITS_{rule.field.upper()}", "")
    if rule.values is not None:
        return value in rule.values
    return value.isdigit() and int(value) > 0


def metric_priority(record: cabc.Mapping[str, str]) -> Priority:
    """Choose the priority journald records a metric at.

    Parameters
    ----------
    record : Mapping[str, str]
        The validated prefixed fields of one native record.

    Returns
    -------
    Priority
        The most severe priority of any matching rule, ``INFO`` when none
        matches.

    Examples
    --------
    >>> metric_priority({"BUILD_LIMITS_EVENT": "internal_error"}).name
    'ERR'
    >>> metric_priority({"BUILD_LIMITS_EVENT": "gauges"}).name
    'INFO'
    """
    priority = Priority.INFO
    for rule in RULES:
        if _matches(rule, record):
            priority = min(priority, rule.priority)
    return priority


def line_prefix(
    priority: Priority,
    stream: typ.TextIO,
    environ: cabc.Mapping[str, str] | None = None,
) -> str:
    """Prefix a diagnostic line with its priority where the journal reads it.

    Parameters
    ----------
    priority : Priority
        The priority the line is written at.
    stream : IO[str]
        The stream the line is written to.
    environ : Mapping[str, str] | None
        The environment naming systemd's journal stream; ``os.environ`` when
        ``None``.

    Returns
    -------
    str
        ``<N>`` for a non-default priority written to the journal stream, and
        an empty string otherwise, so a terminal or a redirected file never
        shows a literal ``<4>``.

    Examples
    --------
    >>> import io
    >>> line_prefix(Priority.WARNING, io.StringIO(), {})
    ''
    """
    if priority is Priority.INFO:
        return ""
    resolved = os.environ if environ is None else environ
    if journal_stream(stream, resolved) is not JournalStream.JOURNAL:
        return ""
    return f"<{int(priority)}>"
