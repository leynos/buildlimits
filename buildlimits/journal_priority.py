"""Map each supervisor fault, recovery and archive state to a syslog priority.

Operators look for trouble with ``journalctl -p warning``, so a fault that is
written at the default priority is invisible to the first check they make.
This module defines the priorities the supervisor writes, and holds the table
that says which metric record is written at which priority
(:func:`metric_priority`, which becomes journald's ``PRIORITY`` field).

Stop-progress diagnostics use the same table as their metric records through
:func:`buildlimits.stop_report_publication.priority_for`. Other diagnostic call sites
name their :class:`Priority` directly. For standard error connected to the
journal, :func:`buildlimits.journal_stream.line_prefix` renders the priority as
a leading ``<N>`` that systemd parses. The tests in
``tests/test_journal_line_priority.py`` and ``tests/test_journal_metric_priority.py``
check the call sites and shared stop rules.

This module is pure policy: it reads no environment and touches no stream.
Deciding whether a stream is the journal's belongs to
:mod:`buildlimits.journal_stream`.

Priorities annotate records that already exist: they add no line and no
identifier-bearing field, so the identifier-free vocabularies of ADR 013 are
untouched. The one field added for the table's sake is the counter
``oom_rank_refusals``. The table is also documented for operators in the
users' guide; a test ties the two.
"""

import dataclasses as dc
import enum
import typing as typ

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
    every : int | None
        For a counter rule: match only the first count and each multiple of
        this number, so a repeated fault warns at a bounded rate.

    Examples
    --------
    >>> Rule("health_changed", Priority.WARNING, "health", frozenset({"x"})).event
    'health_changed'
    """

    event: str
    priority: Priority
    field: str | None = None
    values: frozenset[str] | None = None
    every: int | None = None


# A refused OOM ranking repeats for every compile, so the running count warns
# on the first refusal and then once per this many; the rest stay at info.
OOM_REFUSAL_WARNING_EVERY = 100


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
    # A stop that outlasts the drain timeout is slow; at five timeouts it is
    # blocked and needs an operator (ADR 018).
    Rule("stop_progress", Priority.WARNING, "stop_stage", _tokens("slow")),
    Rule("stop_progress", Priority.ERR, "stop_stage", _tokens("blocked")),
    Rule("stop_progress_failed", Priority.WARNING),
    Rule("cache_reachability", Priority.WARNING, "reachable", _tokens("0")),
    Rule("pool_failure", Priority.WARNING),
    Rule("observation_failure", Priority.WARNING),
    Rule(
        "oom_rank_failure",
        Priority.WARNING,
        "oom_rank_refusals",
        every=OOM_REFUSAL_WARNING_EVERY,
    ),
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
            "archive_backlog",
            "version_mismatch",
            "salt_unavailable",
            "clock_skew",
            "stop_timeout",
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
    "server_drain_settle",
    "shim_rank_fallback",
    "rank_report_failure",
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


type Fields = cabc.Mapping[str, int | str | None]


def _matches(rule: Rule, event: str, fields: Fields) -> bool:
    """Report whether an event and its fields are in a rule's state.

    Returns
    -------
    bool
        True when the event is the rule's and carries its state. A counter is
        an ``int`` by the time it arrives, and one that is not a positive
        count (``None`` for text the producer never writes) never matches, so
        a malformed field cannot raise or escalate a record.

    Examples
    --------
    >>> rule = Rule("health_changed", Priority.WARNING, "health", frozenset({"x"}))
    >>> _matches(rule, "health_changed", {"health": "x"})
    True
    """
    if event != rule.event:
        return False
    if rule.field is None:
        return True
    value = fields.get(rule.field)
    if rule.values is not None:
        return value in rule.values
    if not isinstance(value, int) or value <= 0:
        return False
    return rule.every is None or value == 1 or value % rule.every == 0


def metric_priority(event: str, fields: Fields) -> Priority:
    """Choose the priority journald records a metric at.

    The policy reads the schema's own names: the event, and each field by its
    unprefixed name with counters already parsed to integers. The emitter
    supplies that while the record is still structured
    (:func:`buildlimits.metric_priority.metric_facts`), so no serialized key is
    ever read.

    Parameters
    ----------
    event : str
        The metric event name.
    fields : Mapping[str, int | str | None]
        Each field by its schema name. Counters are ``int``, or ``None`` when
        the producer's text was not a count.

    Returns
    -------
    Priority
        The most severe priority of any matching rule, ``INFO`` when none
        matches.

    Examples
    --------
    >>> metric_priority("internal_error", {}).name
    'ERR'
    >>> metric_priority("gauges", {}).name
    'INFO'
    """
    priority = Priority.INFO
    for rule in RULES:
        if _matches(rule, event, fields):
            priority = min(priority, rule.priority)
    return priority
