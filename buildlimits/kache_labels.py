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

from buildlimits.kache_events import EventTail
from buildlimits.kache_join import AdmittedRequest, resolve, unavailable_evidence
from buildlimits.outcome_request_label import KacheEvidence
from buildlimits.request_collector import exit_evidence
from buildlimits.request_composer import ComposedLaunch, EventLabelled, Unlabelled

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit


EVENTS_FILE = "events.jsonl"
"""The log's name inside kache's runtime directory, which is the store."""

SLACK_SECONDS = 1.0
"""How far either side of a request's life an event may fall."""

HORIZON_SECONDS = 30.0
"""How long an ended request stays a possible peer of a later one."""

MAX_REMEMBERED = 1024
"""Soft cap; live requests can keep the remembered count above this value."""

_RUNTIME_VARIABLE = "KACHE_RUNTIME_DIR"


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


@dc.dataclass(slots=True)
class _Remembered:
    """One admitted request and whether its evidence was collected."""

    request: AdmittedRequest
    can_join: bool = True
    is_collected: bool = False


class KacheLabels:
    """Per-request evidence for kache groups, joined from its event log."""

    def __init__(
        self,
        events_path: Path,
        *,
        clock: cabc.Callable[[], float] = time.time,
        slack: float = SLACK_SECONDS,
    ) -> None:
        """Start tailing ``events_path`` from the end of any existing log."""
        self._tail = EventTail(events_path)
        self._clock = clock
        self._slack = slack
        self._requests: dict[str, _Remembered] = {}
        self._lost_until = float("-inf")
        self._fallback_counts: dict[str, int] = {}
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

    def start(self) -> None:
        """Do nothing; ``EventTail`` anchored the log during construction."""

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
        absolute = str(Path(cwd) / out_dir) if out_dir else ""
        request = AdmittedRequest(group_id, name, absolute, self._clock(), None)
        item = _Remembered(request)
        if _RUNTIME_VARIABLE in env:
            self._fallback(item, "events_unavailable")
        elif not name or not out_dir:
            self._fallback(item, "request_unparsed")
        self._remember(item)
        return EventLabelled(unchanged.argv, unchanged.env)

    def _fallback(self, item: _Remembered, reason: str) -> None:
        """Keep a possible writer even when its own evidence is unusable."""
        self._fallback_counts[reason] = self._fallback_counts.get(reason, 0) + 1
        item.can_join = False

    def _remember(self, entry: _Remembered) -> None:
        """Withhold windows that could include an evicted writer's events."""
        self._requests[entry.request.group_id] = entry
        while len(self._requests) > MAX_REMEMBERED:
            oldest = next(
                (
                    group
                    for group, item in self._requests.items()
                    if item.request.ended is not None
                ),
                None,
            )
            if oldest is None:
                break
            ended = self._requests.pop(oldest).request.ended
            if ended is not None:
                self._lost_until = max(self._lost_until, ended + self._slack)

    def _can_resolve(self, item: _Remembered) -> bool:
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
            floor > max(self._tail.last_gap, self._lost_until),
        ))

    def take(self, group_id: str, exit_: Exit | None) -> KacheEvidence | None:
        """Join one ended group to the log, once.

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
        self._tail.read_new(seen_at=now)
        peers = tuple(
            other.request for key, other in self._requests.items() if key != group_id
        )
        resolution = (
            resolve(item.request, peers, self._tail.events, self._slack)
            if self._can_resolve(item)
            else unavailable_evidence()
        )
        self._tail.claim(resolution.claimed)
        item.request = dc.replace(item.request, is_awaiting=resolution.is_awaiting)
        self._expire(now)
        return KacheEvidence(exit_evidence(exit_), resolution.verdict)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran."""
        self._requests.pop(group_id, None)

    def _expire(self, now: float) -> None:
        """Drop ended requests and events no live request can still use."""
        live = [
            item.request.started
            for item in self._requests.values()
            if item.request.ended is None
        ]
        floor = min(live, default=now) - self._slack
        cutoff = min(floor, now - HORIZON_SECONDS)
        for group, item in tuple(self._requests.items()):
            ended = item.request.ended
            if ended is not None and ended + self._slack < cutoff:
                del self._requests[group]
        self._tail.prune_before(cutoff)
