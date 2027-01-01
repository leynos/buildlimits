"""Deliver observations to OomRanker, the metric emitter and the warning sink.

RankReportChannel and the pure parser do not depend on this effect adapter.
"""

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.oom_rank import OomRanker
    from buildlimits.rank_report_channel import ReportFailure


_WARNINGS = {
    "prepare": (
        "compiler ranking report channel cannot be prepared; "
        "category={category}; refusals may be invisible (not logged again)"
    ),
    "poll": (
        "compiler ranking {operation} report cannot be read; "
        "category={category}; refusals may be invisible (not logged again)"
    ),
    "fallback": (
        "cache-miss compile cannot be ranked ({reason}); it keeps the cache "
        "server's score (not logged again)"
    ),
    "refusal": (
        "the compiler shim could not raise oom_score_adj to {score} "
        "(reason={reason}, refusals={count}); cache-miss compiles keep the "
        "cache server's score (not logged again)"
    ),
}


class RefusalReporter:
    """Deliver ranking observations through injected counter, sink and emitter.

    For example, observe("other") counts every refusal while offering one
    operator diagnostic per supervisor. Counting and delivery stay together
    because every observation must increment before its warning is considered,
    and one owner bounds warning frequency across ranking and label policies.
    OomRanker owns the refusal total, while this adapter routes its observation
    and channel/fallback metrics through injected effects. It owns no files.
    """

    def __init__(
        self,
        score: int,
        ranker: OomRanker | None,
        sink: cabc.Callable[[str], None],
        emit: cabc.Callable[..., None] | None = None,
    ) -> None:
        """Bind effects without creating report files.

        Parameters
        ----------
        score : int
            The configured target, named in the refusal warning.
        ranker : OomRanker | None
            Owns the refusal total. Without it each refusal is counted as one.
        sink : Callable[[str], None]
            Receives each rendered warning. An ``OSError`` from it is ignored.
        emit : Callable[..., None] | None
            Receives metric events and their fields, or None to record none.
        """
        self._score = score
        self._ranker = ranker
        self._sink = sink
        self._emit = emit
        self._warned: set[str] = set()
        self._channel_count = 0
        self._fallback_count = 0

    def warn_once(self, key: str, **fields: object) -> None:
        """Offer a rendered warning once under its closed owner-selected key.

        Parameters
        ----------
        key : str
            Identifies one warning. The text before any ``:`` selects the
            message (``prepare``, ``poll``, ``fallback`` or ``refusal``); a
            key already used offers nothing.
        **fields : object
            The values that message formats, besides ``score``.
        """
        if key not in self._warned:
            self._warned.add(key)
            message = _WARNINGS[key.partition(":")[0]].format(
                score=self._score, **fields
            )
            with contextlib.suppress(OSError):
                self._sink(message)

    def preparation_failed(self, category: str = "other") -> None:
        """Count unavailable preparation and offer its separate warning.

        Parameters
        ----------
        category : str
            ``missing``, ``denied`` or ``other``.
        """
        self._record_channel("prepare", category)
        self.warn_once("prepare", category=category)

    def report_failure(self, failure: ReportFailure) -> None:
        """Count channel faults while bounding the operator diagnostic.

        Parameters
        ----------
        failure : ReportFailure
            The channel operation that failed and its category.
        """
        self._record_channel(failure.operation, failure.category)
        self.warn_once("poll", operation=failure.operation, category=failure.category)

    def fallback(self, reason: str) -> None:
        """Count unwrapped ranked launches independently of outcome recording.

        Parameters
        ----------
        reason : str
            The closed reason a launch could not be wrapped.
        """
        self._fallback_count += 1
        self._record(
            "shim_rank_fallback",
            shim_rank_reason=reason,
            shim_rank_fallbacks=self._fallback_count,
        )
        self.warn_once("fallback:" + reason, reason=reason)

    def observe(self, reason: str) -> None:
        """Count each observed refusal before offering its first diagnostic.

        Parameters
        ----------
        reason : str
            ``invalid`` or ``other``, as the parser classifies a refusal
            record.
        """
        count = 1
        if self._ranker is not None:
            self._ranker.observe_failure(reason)
            count = self._ranker.failures
        self.warn_once("refusal", reason=reason, count=count)

    def _record_channel(self, operation: str, category: str) -> None:
        """Count a bounded channel operation failure."""
        self._channel_count += 1
        self._record(
            "rank_report_failure",
            rank_report_operation=operation,
            rank_report_category=category,
            rank_report_failures=self._channel_count,
        )

    def _record(self, event: str, **fields: object) -> None:
        """Deliver through the failure-isolated observation boundary."""
        if self._emit is not None:
            self._emit(event, **fields)
