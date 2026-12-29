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
from pathlib import Path

from buildlimits.kache_directory import output_directory
from buildlimits.kache_events import EventTail
from buildlimits.kache_fallbacks import FallbackPolicy
from buildlimits.kache_file import OSFileReader
from buildlimits.kache_join import (
    AdmittedRequest,
    Resolution,
    resolve,
    unavailable_evidence,
)
from buildlimits.kache_request_ledger import RememberedRequest, RequestLedger
from buildlimits.outcome_request_label import KacheEvidence
from buildlimits.request_collector import exit_evidence
from buildlimits.request_composer import ComposedLaunch, EventLabelled, Unlabelled

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit
    from buildlimits.kache_file import FileReader


EVENTS_FILE = "events.jsonl"
"""The log's name inside kache's runtime directory, which is the store."""

SLACK_SECONDS = 1.0
"""How far either side of a request's life an event may fall."""


def _option(argv: cabc.Sequence[str], name: str) -> str | None:
    """Return the value of ``--name VALUE`` or ``--name=VALUE``, if present.

    Returns
    -------
    str | None
        The last such value, or ``None``.
    """
    found = None
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            found = argv[index + 1]
        elif item.startswith(f"{name}="):
            found = item.partition("=")[2]
    return found


class KacheLabels:
    """Per-request evidence for kache groups, joined from its event log."""

    start: cabc.Callable[[], None]

    def __init__(
        self,
        events_path: Path,
        *,
        reader: FileReader | None = None,
        clock: cabc.Callable[[], float] = time.time,
        slack: float = SLACK_SECONDS,
    ) -> None:
        """Prepare the label source without reading the event log.

        Call start before admitting requests to anchor existing history.

        Parameters
        ----------
        events_path : Path
            Configured local event log, anchored only when start is called.
        reader : FileReader | None
            Filesystem operations, defaulting to OSFileReader at composition.
        clock : Callable[[], float]
            Epoch seconds, defaulting to wall time to match kache timestamps.
        slack : float
            Seconds widening both boundaries of each request's event window.
        """
        self._tail = EventTail(
            events_path, reader=reader if reader is not None else OSFileReader()
        )
        # LabelSource.start is the owned tail's anchoring command.
        self.start = self._tail.start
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
        name = _option(argv, "--crate-name") or ""
        out_dir = _option(argv, "--out-dir")
        absolute = output_directory(str(Path(cwd) / out_dir)) if out_dir else None
        request = AdmittedRequest(group_id, name, absolute, self._clock(), None)
        item = RememberedRequest(request)
        if self._policy.runtime_overridden(env):
            self._fallback(item, "events_unavailable")
        elif not name or not out_dir:
            self._fallback(item, "request_unparsed")
        self._ledger.remember(item)
        return EventLabelled(unchanged.argv, unchanged.env)

    def _fallback(self, item: RememberedRequest, reason: str) -> None:
        """Keep a possible writer even when its own evidence is unusable."""
        self._policy.record(reason)
        item.can_join = False

    def _can_resolve(self, item: RememberedRequest) -> bool:
        """Check that the request has complete writer and event histories.

        Returns
        -------
        bool
            Whether this window is safe to pass to the join.
        """
        floor = item.request.started - self._slack
        return all((
            item.can_join,
            self._tail.is_caught_up,
            floor > max(self._tail.last_gap, self._ledger.lost_until),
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
        now = self._clock()
        item.is_collected = True
        item.request = dc.replace(item.request, ended=now)
        read_result = self._tail.refresh_events(seen_at=now)
        resolution = self._join(item, has_read_error=read_result.has_read_error)
        return self._apply(item, resolution, exit_, now)

    def _join(self, item: RememberedRequest, *, has_read_error: bool) -> Resolution:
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
            resolve(item.request, peers, self._tail.events, self._slack)
            if not has_read_error and self._can_resolve(item)
            else unavailable_evidence()
        )

    def _apply(
        self,
        item: RememberedRequest,
        resolution: Resolution,
        exit_: Exit | None,
        now: float,
    ) -> KacheEvidence:
        """Apply claims and retention effects after the join decision.

        Returns
        -------
        KacheEvidence
            Exit evidence together with the resolved cache verdict.
        """
        self._tail.claim(resolution.claimed)
        item.request = dc.replace(item.request, is_awaiting=resolution.is_awaiting)
        self._tail.prune_before(self._ledger.expire(now))
        return KacheEvidence(exit_evidence(exit_), resolution.verdict)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran."""
        self._requests.pop(group_id, None)
