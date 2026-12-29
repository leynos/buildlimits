"""Label kache requests from kache's own event log (ADR 014 D9).

Unlike sccache, kache runs the compiler in the client's own scope and makes no
call at all on a hit, so a compiler shim proves nothing about it (and a shim
path would change kache's compiler key). kache does write one event per
request. This source therefore composes a kache request exactly as the caller
sent it, remembers who was admitted, and at the group's end joins the request
to the event log through :mod:`buildlimits.kache_join`. A request that cannot
be joined is left unattributed under a closed reason; nothing here guesses.

Every failure falls back or withholds: nothing in this module can fail a build.
"""

import dataclasses as dc
import time
import types
import typing as typ

from buildlimits.kache_events import AnchorOutcome, EventTail, RefreshResult
from buildlimits.kache_fallbacks import FallbackPolicy
from buildlimits.kache_join import (
    AdmittedRequest,
    Resolution,
    resolve,
    unavailable_evidence,
)
from buildlimits.kache_request_args import ParsedRequest, parse_request
from buildlimits.kache_request_ledger import RememberedRequest, RequestLedger
from buildlimits.outcome_request_label import KacheEvidence
from buildlimits.request_collector import exit_evidence
from buildlimits.request_composer import ComposedLaunch, EventLabelled, Unlabelled

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.kache_file import FileReader
    from buildlimits.kache_join import KacheEvent


EVENTS_FILE = "events.jsonl"
"""The log's name inside kache's runtime directory, which is the store."""

SLACK_SECONDS = 1.0
"""How far either side of a request's life an event may fall."""


class KacheLabels:
    """Per-request evidence for kache groups, joined from its event log."""

    def __init__(
        self,
        events_path: Path,
        *,
        reader: FileReader,
        clock: cabc.Callable[[], float] = time.time,
        slack: float = SLACK_SECONDS,
    ) -> None:
        """Prepare the label source without reading the event log.

        Call start before admitting requests to anchor existing history.

        Parameters
        ----------
        events_path : Path
            Configured local event log, anchored only when start is called.
        reader : FileReader
            Explicit filesystem operations supplied by the composition edge.
        clock : Callable[[], float]
            Epoch seconds, defaulting to wall time to match kache timestamps.
        slack : float
            Seconds widening both boundaries of each request's event window.
        """
        self._tail = EventTail(events_path, reader=reader)
        self._clock = clock
        self._slack = slack
        self._ledger = RequestLedger(slack)
        self._requests = self._ledger.requests
        self._policy = FallbackPolicy()
        self._fallback_counts = self._policy.counts
        self.fallbacks: cabc.Mapping[str, int] = types.MappingProxyType(
            self._fallback_counts
        )
        self.evidence: cabc.Mapping[str, int] = types.MappingProxyType(
            self._tail.counts
        )

    def start(self) -> None:
        """Anchor the tail and account for an explicit unavailable outcome.

        The tail retains the existing unknown-boundary flag, so the first
        complete refresh still withholds requests spanning that uncertainty.
        """
        outcome = self._tail.start()
        if outcome is AnchorOutcome.UNAVAILABLE:
            self._tail.record_read_error()

    @property
    def is_windowed(self) -> bool:
        """Kache's event log labels requests without counter-window readings."""
        return False

    def compose_and_reserve(
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        group_id: str | None,
        cwd: str,
        /,
    ) -> ComposedLaunch:
        """Remember one kache request and leave its composition untouched.

        Returns
        -------
        ComposedLaunch
            The caller's own argv and environment; labelled when the request
            names its crate and output directory and the log is where kache
            will write it.
        """
        unchanged = Unlabelled(tuple(argv), dict(env))
        if group_id is None:
            return unchanged
        self._remember_request(parse_request(argv, cwd), env, group_id)
        return EventLabelled(unchanged.argv, unchanged.env)

    def _remember_request(
        self, parsed: ParsedRequest, env: cabc.Mapping[str, str], group_id: str
    ) -> None:
        """Apply fallback and ledger commands to a parsed request identity.

        For example, a request without an output directory remains a possible
        writer while its own evidence is withheld.
        """
        request = AdmittedRequest(
            group_id, parsed.crate_name, parsed.out_dir, self._clock(), None
        )
        item = RememberedRequest(request)
        if self._policy.runtime_overridden(env):
            self._fallback(item, "events_unavailable")
        elif not parsed.crate_name or parsed.out_dir is None:
            self._fallback(item, "request_unparsed")
        self._ledger.remember(item)

    def _fallback(self, item: RememberedRequest, reason: str) -> None:
        """Keep a possible writer even when its own evidence is unusable."""
        self._policy.record(reason)
        item.can_join = False

    def _can_resolve(self, item: RememberedRequest, reading: RefreshResult) -> bool:
        """Check that the request has complete writer and event histories.

        Returns
        -------
        bool
            Whether this window is safe to pass to the join.
        """
        floor = item.request.started - self._slack
        return all((
            item.can_join,
            reading.is_caught_up,
            floor > max(reading.last_gap, self._ledger.lost_until),
        ))

    def take(self, group_id: str, exit_: Exit | None) -> KacheEvidence | None:
        """Read new events, collect one group and mutate retention state once.

        Returns
        -------
        KacheEvidence | None
            The group's exit and join verdict, or ``None`` when the group was
            not planned here or its evidence was already collected.
        """
        item = self._requests.get(group_id)
        if item is None or item.is_collected:
            return None
        return self._collect(item, exit_, self._clock())

    def _collect(
        self, item: RememberedRequest, exit_: Exit | None, now: float
    ) -> KacheEvidence:
        """Refresh, decide, claim and expire one request at an explicit time.

        Returns
        -------
        KacheEvidence
            The collected exit and verdict after applying retention commands.
        """
        item.is_collected = True
        item.request = dc.replace(item.request, ended=now)
        reading = self._tail.refresh_events(seen_at=now)
        resolution = self._join(item, reading, self._tail.events)
        self._tail.claim(resolution.claimed)
        item.request = dc.replace(item.request, is_awaiting=resolution.is_awaiting)
        self._ledger.expire(now, self._tail.prune_before)
        return KacheEvidence(exit_evidence(exit_), resolution.verdict)

    def _join(
        self,
        item: RememberedRequest,
        reading: RefreshResult,
        events: tuple[KacheEvent, ...],
    ) -> Resolution:
        """Compute a verdict without changing requests, events or counters.

        Returns
        -------
        Resolution
            The pure join result and its proposed claims.
        """
        peers = tuple(
            other.request
            for key, other in self._requests.items()
            if key != item.request.group_id
        )
        return (
            resolve(item.request, peers, events, self._slack)
            if not reading.has_read_error and self._can_resolve(item, reading)
            else unavailable_evidence()
        )

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran."""
        self._requests.pop(group_id, None)
