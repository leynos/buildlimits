"""Validate and decode native journal metric fields.

MetricsSink specifies the transport. refusal_reason, exit_outcome, bounded_field
and decode_native_fields validate measurements using metrics_schema vocabulary.
The metrics
module re-exports these helpers for emitters and command adapters.
"""

import math
import typing as typ

from buildlimits.journal_priority import Priority
from buildlimits.metrics_schema import (
    BOOLEANS,
    DURATIONS,
    FIELD_KINDS,
    MAX_COUNTER,
    REASONS,
    VOCABULARIES,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit


class MetricsSink(typ.Protocol):
    """Transport for a validated native journal record."""

    def emit(
        self, record: cabc.Mapping[str, str], /, *, priority: Priority = Priority.INFO
    ) -> bool:
        """Send one bounded record.

        Parameters
        ----------
        record : Mapping[str, str]
            ASCII native journal fields with a fixed vocabulary.
        priority : Priority
            The priority the emitter decided; the transport only writes it.

        Returns
        -------
        bool
            Whether the record reached its destination. A transport configured
            to discard records deliberately reports ``True``; one that wanted
            to send but could not reports ``False``, so a caller that must know
            what the operator saw can tell the two apart.
        """


def refusal_reason(reason: str) -> str:
    """Map a refusal to the fixed vocabulary without retaining raw text.

    Parameters
    ----------
    reason : str
        The protocol's refusal reason.

    Returns
    -------
    str
        A known token, or ``other``.
    """
    token = reason.replace("-", "_")
    return token if token in REASONS else "other"


def exit_outcome(exit_: Exit) -> str:
    """Classify an exit without recording an exit code or signal number.

    Parameters
    ----------
    exit_ : Exit
        The compiler or supervisor's ending.

    Returns
    -------
    str
        ``completed``, ``failed``, ``signalled`` or ``unknown``.
    """
    if exit_.signal is not None:
        return "signalled"
    if exit_.code is None:
        return "unknown"
    return "completed" if exit_.code == 0 else "failed"


def bounded_field(name: str, value: object) -> str | None:
    """Validate a scalar against its field's kind and cap numeric values.

    Parameters
    ----------
    name : str
        An unprefixed, lower-case schema field.
    value : object
        The proposed scalar; arbitrary text and structured values are refused.

    Returns
    -------
    str | None
        The native text value, or ``None`` for an invalid field.
    """
    match FIELD_KINDS.get(name):
        case "token":
            return (
                value
                if isinstance(value, str) and value in VOCABULARIES[name]
                else None
            )
        case "boolean":
            return str(int(value)) if isinstance(value, bool) else None
        case "counter":
            return _number(name, value)
        case _:
            return None


def decode_native_fields(raw: cabc.Mapping[str, object]) -> dict[str, str]:
    """Copy only schema-owned measurements from native journal fields.

    Parameters
    ----------
    raw : Mapping[str, object]
        Native journal data whose prefixed measurement values must be text.
        Source, event and journal-unit trust are validated by the caller.

    Returns
    -------
    dict[str, str]
        Unprefixed canonical measurements. Missing, invalid and unknown fields
        are omitted independently; no raw values or identifiers are retained.

    Examples
    --------
    >>> decode_native_fields({"BUILD_LIMITS_QUEUED": "02", "MESSAGE": "private"})
    {'queued': '2'}
    """
    fields = {}
    for name in FIELD_KINDS:
        value = _native_field(name, raw.get(f"BUILD_LIMITS_{name.upper()}"))
        if value is not None:
            fields[name] = value
    return fields


def _native_field(name: str, value: object) -> str | None:
    """Decode scalar native text without accepting journal arrays or free text.

    Returns
    -------
    str | None
        Canonical bounded text, or no value when invalid.
    """
    if not isinstance(value, str):
        return None
    if name in BOOLEANS:
        return value if value in {"0", "1"} else None
    if FIELD_KINDS[name] == "counter":
        try:
            number = float(value) if name in DURATIONS else int(value)
        except ValueError:
            return None
        return bounded_field(name, number)
    return bounded_field(name, value)


def _number(name: str, value: object) -> str | None:
    """Bound counts as integers and durations as finite rounded seconds.

    Returns
    -------
    str | None
        The capped text value, or no value when invalid.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value < 0:
        return None
    if name in DURATIONS:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return f"{min(value, MAX_COUNTER):.3f}"
    if not isinstance(value, int):
        return None
    return str(min(value, MAX_COUNTER))
