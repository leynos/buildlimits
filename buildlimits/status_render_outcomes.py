"""Render the optional cache-outcome recording section of the status summary.

The line carries only bounded counts drawn from closed vocabularies: nothing
here names an attempt, a generation, a path or a cache key. Keeping the section
apart from the rest of the summary lets its counters grow without crowding the
status renderer.
"""

import typing as typ

from buildlimits.status_sections import section_of

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"
_SNAPSHOT_UNAVAILABLE_LINE = "cache outcomes status unavailable"

__all__ = ["outcome_lines"]


def outcome_lines(state: cabc.Mapping[str, object]) -> list[str]:
    """Render the optional outcome-recording state without private values.

    Returns
    -------
    list[str]
        The fixed optional section, or an empty list when absent.
    """
    section = section_of(state, "cache_outcomes")
    if section is None:
        return []
    if section.get("enabled") is not True:
        if section.get("reason") == _SNAPSHOT_UNAVAILABLE:
            return [_SNAPSHOT_UNAVAILABLE_LINE]
        return [_disabled_line(section)]
    line = (
        "cache outcomes recording: "
        f"{section.get('attributed', 0)} attributed, "
        f"{section.get('readings', 0)} readings"
    )
    line += _counted_clauses(section)
    reason = section.get("last_reason")
    return [line if not isinstance(reason, str) else f"{line}; last reason {reason}"]


def _counted_clauses(section: cabc.Mapping[str, object]) -> str:
    """Return the phrase for each non-zero count the recorder publishes.

    A zero count is omitted, so a healthy line stays as short as it was before
    the counters existed.

    Returns
    -------
    str
        The clauses, each starting with a comma, or the empty string.
    """
    clauses = _label_clause(section) + _omission_clause(section)
    counts = (
        ("offered_uncorrelated_rows", "offered without a correlation pair"),
        ("offered_repeated_attempts", "offered repeating an attempt identity"),
    )
    for name, description in counts:
        value = section.get(name, 0)
        if isinstance(value, int) and value:
            clauses += f", {value} {description}"
    return clauses


def _label_clause(section: cabc.Mapping[str, object]) -> str:
    """Return the per-request label rate and why launches fell back to windows.

    Returns
    -------
    str
        The clause, or the empty string when nothing was labelled and nothing
        fell back.
    """
    return (
        _labelled_clause(section)
        + _fallback_clause(section)
        + _evidence_clause(section)
    )


def _labelled_clause(section: cabc.Mapping[str, object]) -> str:
    """Return the labelled request count when it is positive.

    Returns
    -------
    str
        The count clause, or an empty string when no requests were labelled.

    Examples
    --------
    >>> _labelled_clause({"labelled": 2, "outcomes": 5})
    ', 2 labelled of 5 outcomes'
    """
    labelled = section.get("labelled", 0)
    if not isinstance(labelled, int) or labelled <= 0:
        return ""
    return f", {labelled} labelled of {section.get('outcomes', 0)} outcomes"


def _fallback_clause(section: cabc.Mapping[str, object]) -> str:
    """Return sorted fallback counts when any launches used a window.

    Returns
    -------
    str
        The fallback clause, or an empty string when no fallback was recorded.

    Examples
    --------
    >>> _fallback_clause({"label_fallbacks": {"late": 1}})
    ', window fallbacks: late 1'
    """
    fallbacks = section.get("label_fallbacks")
    if not isinstance(fallbacks, dict) or not fallbacks:
        return ""
    shown = ", ".join(f"{name} {count}" for name, count in sorted(fallbacks.items()))
    return f", window fallbacks: {shown}"


def _evidence_clause(section: cabc.Mapping[str, object]) -> str:
    """Return non-zero kache log evidence, excluding its event total.

    Returns
    -------
    str
        The evidence clause, or an empty string when no evidence was recorded.

    Examples
    --------
    >>> _evidence_clause({"label_evidence": {"events": 3, "matched": 2}})
    ', kache log: matched 2'
    """
    evidence = section.get("label_evidence")
    if not isinstance(evidence, dict):
        return ""
    seen = ", ".join(
        f"{name} {count}"
        for name, count in sorted(evidence.items())
        if isinstance(count, int) and count and name != "events"
    )
    if not seen:
        return ""
    return f", kache log: {seen}"


def _omission_clause(section: cabc.Mapping[str, object]) -> str:
    """Return the omission clause, or the empty string when none were omitted.

    Returns
    -------
    str
        The count and its two closed reasons.
    """
    omitted = section.get("record_omitted", 0)
    if not isinstance(omitted, int) or not omitted:
        return ""
    return (
        f", {omitted} omitted "
        f"({section.get('record_omitted_key', 0)} without a key, "
        f"{section.get('record_omitted_label_time', 0)} without a label time)"
    )


def _disabled_line(section: cabc.Mapping[str, object]) -> str:
    """Say why recording stopped, without inventing a reason.

    The renderer appends ``last_reason`` only when the supplied snapshot holds
    a string. Construction failure and a shell fault after startup both publish
    the fixed disabled description, so no earlier reading reason survives those
    paths.

    Returns
    -------
    str
        The disabled headline, with the last closed reason when reported.
    """
    headline = "cache outcomes disabled after an internal failure"
    reason = section.get("last_reason")
    return (
        headline if not isinstance(reason, str) else f"{headline}; last reason {reason}"
    )
