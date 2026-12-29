"""Emit bounded, identifier-free compile-admission records.

Validation helpers are re-exported from metrics_validation and warning delivery
from metrics_warning. Callers explicitly select whether a lost record can warn.
"""

import typing as typ

from buildlimits.metric_priority import record_priority
from buildlimits.metrics_schema import (
    BOOLEANS as BOOLEANS,
)
from buildlimits.metrics_schema import (
    COUNTERS as COUNTERS,
)
from buildlimits.metrics_schema import (
    DURATIONS as DURATIONS,
)
from buildlimits.metrics_schema import (
    EVENTS as EVENTS,
)
from buildlimits.metrics_schema import (
    FIELD_KINDS as FIELD_KINDS,
)
from buildlimits.metrics_schema import (
    MAX_COUNTER as MAX_COUNTER,
)
from buildlimits.metrics_schema import (
    OUTCOMES as OUTCOMES,
)
from buildlimits.metrics_schema import (
    REASONS as REASONS,
)
from buildlimits.metrics_schema import (
    SUPERVISOR_WIDE_FIELDS as SUPERVISOR_WIDE_FIELDS,
)
from buildlimits.metrics_schema import (
    VOCABULARIES as VOCABULARIES,
)
from buildlimits.metrics_validation import (
    MetricsSink as MetricsSink,
)
from buildlimits.metrics_validation import (
    bounded_field as bounded_field,
)
from buildlimits.metrics_validation import (
    decode_native_fields as decode_native_fields,
)
from buildlimits.metrics_validation import (
    exit_outcome as exit_outcome,
)
from buildlimits.metrics_validation import (
    refusal_reason as refusal_reason,
)
from buildlimits.metrics_warning import deliver_warning

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.admission_state import Counts


class NullSink:
    """Discard metrics when no transport is available."""

    @staticmethod
    def emit(_record: cabc.Mapping[str, str], /, **_options: object) -> bool:
        """Discard a record.

        Parameters
        ----------
        _record : Mapping[str, str]
            The already validated record, intentionally discarded.
        **_options : object
            Transport options such as ``priority``, equally discarded.

        Returns
        -------
        bool
            ``True``: nothing was configured to send, so no send was lost.
        """
        return True


class MetricsPort(typ.Protocol):
    """Failure-isolated domain port for metric events."""

    def emit(
        self, event: str, *, warn_on_loss: object = True, **fields: object
    ) -> bool:
        """Record one event without affecting admission.

        Parameters
        ----------
        event : str
            A member of the event catalogue.
        warn_on_loss : object
            Only an explicit False suppresses the diagnostic on delivery failure.
        **fields : object
            Scalar measurements whose names fix their kinds.

        Returns
        -------
        bool
            Whether the event reached its destination; see
            :meth:`MetricsSink.emit`.
        """


class MetricsSummaryPort(typ.Protocol):
    """Read the bounded losses retained by one metrics emitter."""

    @property
    def dropped_records(self) -> int:
        """The capped number of invalid or undelivered records."""

    @property
    def dropped_fields(self) -> int:
        """The capped number of individually rejected fields."""


class Metrics:
    """Validate records and isolate every sink or warning failure.

    Parameters
    ----------
    sink : MetricsSink | None
        Injected transport; absent means discard records.
    source : str
        ``supervisor`` or ``adapter``.
    warn : Callable[[str], None] | None
        Receives at most one value-free warning; absent keeps emission silent.
        Calls are synchronous, so a supervisor supplies a non-blocking sink.

    Attributes
    ----------
    dropped_records : int
        Capped count of invalid events and transport failures.
    dropped_fields : int
        Capped count of individually rejected fields.
    """

    def __init__(
        self,
        sink: MetricsSink | None = None,
        *,
        source: str = "supervisor",
        warn: cabc.Callable[[str], None] | None = None,
    ) -> None:
        """Bind a transport and validate the emitter's fixed source.

        Raises
        ------
        ValueError
            If the source is outside the schema.
        """
        if source not in {"supervisor", "adapter"}:
            msg = "unknown metrics source"
            raise ValueError(msg)
        self.sink = sink if sink is not None else NullSink()
        self.source = source
        self.warn = warn
        self.dropped_records = 0
        self.dropped_fields = 0
        self._warned = False

    def emit(
        self, event: str, *, warn_on_loss: object = True, **fields: object
    ) -> bool:
        """Emit a bounded record, dropping invalid fields individually.

        Parameters
        ----------
        event : str
            A catalogue event; invalid events drop the whole record.
        warn_on_loss : object
            Only an explicit False suppresses the diagnostic on delivery failure.
        **fields : object
            Unprefixed measurements; unknown names never reach the sink.

        Returns
        -------
        bool
            Whether the sink took the record. ``False`` covers an unknown
            event, a refused field set and a failing transport alike, so a
            caller can avoid acting on a record the operator never received.
        """
        suppress_warning = warn_on_loss is False
        if not isinstance(event, str) or event not in EVENTS:
            self._drop(suppress_warning=suppress_warning)
            return False
        record = {
            "BUILD_LIMITS_SCHEMA": "1",
            "BUILD_LIMITS_SOURCE": self.source,
            "BUILD_LIMITS_EVENT": event,
        }
        kept = self._attach_fields(record, fields, suppress_warning=suppress_warning)
        try:
            accepted = self.sink.emit(record, priority=record_priority(event, kept))
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - telemetry cannot change admission or compiler results.
            self._drop(suppress_warning=suppress_warning)
            return False
        if not accepted:
            self._drop(suppress_warning=suppress_warning)
        return bool(accepted)

    def _attach_fields(
        self,
        record: dict[str, str],
        fields: dict[str, object],
        *,
        suppress_warning: bool,
    ) -> dict[str, str]:
        """Append valid fields, return them for priority, and count invalids.

        Returns
        -------
        dict[str, str]
            Accepted measurement strings.
        """
        kept: dict[str, str] = {}
        for name, value in fields.items():
            bounded = bounded_field(name, value)
            if bounded is None:
                self.dropped_fields = min(MAX_COUNTER, self.dropped_fields + 1)
                self._warning(suppress=suppress_warning)
            else:
                record[f"BUILD_LIMITS_{name.upper()}"] = bounded
                kept[name] = bounded
        return kept

    def _drop(self, *, suppress_warning: bool = False) -> None:
        """Count one lost record without retaining its content."""
        self.dropped_records = min(MAX_COUNTER, self.dropped_records + 1)
        self._warning(suppress=suppress_warning)

    def _warning(self, *, suppress: bool = False) -> None:
        """Warn once, leaving suppressed diagnostics available for later loss."""
        if self._warned or self.warn is None:
            return
        if suppress:
            return
        self._warned = True
        deliver_warning(
            self.warn,
            "dropping compile-admission metrics outside the emission contract",
        )


def gauge_fields(counts: Counts) -> dict[str, int | bool]:
    """Map a domain snapshot to the fixed metric gauge vocabulary.

    Parameters
    ----------
    counts : Counts
        Identifier-free admission state.

    Returns
    -------
    dict[str, int | bool]
        Six gauge values for the validating metrics boundary.
    """
    return {
        "queued": counts.queued,
        "held": counts.held,
        "running": counts.running,
        "draining": counts.draining,
        "server_drain": counts.server_drain,
        "capacity": counts.capacity,
    }
