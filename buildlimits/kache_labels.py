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
import typing as typ
from pathlib import Path

from buildlimits.kache_events import EventTail
from buildlimits.kache_join import AdmittedRequest, resolve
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
"""The most requests remembered, live or ended."""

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
        self._unjoinable: set[str] = set()
        self.fallbacks: dict[str, int] = {}
        self.evidence: dict[str, int] = self._tail.counts

    def start(self) -> None:
        """Keep the tail initialized at the end of the existing log."""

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
        if _RUNTIME_VARIABLE in env:
            return self._fallback(group_id, unchanged, "events_unavailable")
        name = _option(argv, "--crate-name")
        out_dir = _option(argv, "--out-dir")
        if not name or not out_dir:
            return self._fallback(group_id, unchanged, "request_unparsed")
        absolute = str(Path(cwd) / out_dir)
        self._remember(AdmittedRequest(group_id, name, absolute, self._clock(), None))
        return EventLabelled(tuple(argv), dict(env))

    def _fallback(
        self, group_id: str, plan: ComposedLaunch, reason: str
    ) -> ComposedLaunch:
        """Count one launch with no usable event source.

        Returns
        -------
        ComposedLaunch
            The original command reserved for immediate closure at exit.
        """
        self.fallbacks[reason] = self.fallbacks.get(reason, 0) + 1
        self._unjoinable.add(group_id)
        return EventLabelled(plan.argv, plan.env)

    def _remember(self, request: AdmittedRequest) -> None:
        """Add a request, forgetting the oldest ended one past the bound."""
        self._requests[request.group_id] = _Remembered(request)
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
            del self._requests[oldest]

    def take(self, group_id: str, exit_: Exit | None) -> KacheEvidence | None:
        """Join one ended group to the log, once.

        Returns
        -------
        KacheEvidence | None
            The group's exit and join verdict, or ``None`` when the group was
            not planned here or its evidence was already collected.
        """
        if group_id in self._unjoinable:
            self._unjoinable.remove(group_id)
            return KacheEvidence(exit_evidence(exit_), "kache_evidence_missing")
        item = self._requests.get(group_id)
        if item is None or item.is_collected:
            return None
        now = self._clock()
        item.is_collected = True
        item.request = dc.replace(item.request, ended=now)
        self._tail.read_new(seen_at=now)
        if (
            self._tail.is_caught_up
            and item.request.started - self._slack > self._tail.last_gap
        ):
            peers = tuple(
                other.request
                for key, other in self._requests.items()
                if key != group_id
            )
            resolution = resolve(item.request, peers, self._tail.events, self._slack)
            self._tail.claim(resolution.claimed)
            verdict = resolution.verdict
            item.request = dc.replace(
                item.request,
                is_awaiting=verdict in {"kache_evidence_missing", "kache_ambiguous"},
            )
        else:
            # An unread backlog could hold the event, so no label is safe.
            verdict = "kache_evidence_missing"
            item.request = dc.replace(item.request, is_awaiting=True)
        self._expire(now)
        return KacheEvidence(exit_evidence(exit_), verdict)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran."""
        self._unjoinable.discard(group_id)
        self._requests.pop(group_id, None)

    def _expire(self, now: float) -> None:
        """Drop ended requests and events no live request can still use."""
        for group, item in tuple(self._requests.items()):
            ended = item.request.ended
            if ended is not None and ended < now - HORIZON_SECONDS:
                del self._requests[group]
        live = [
            item.request.started
            for item in self._requests.values()
            if item.request.ended is None
        ]
        floor = min(live, default=now) - self._slack
        self._tail.prune_before(min(floor, now - HORIZON_SECONDS))
