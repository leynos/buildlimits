"""Compose a cached request with its shim and collect its evidence (ADR 014).

The supervisor owns two small pieces of runtime state under the user's runtime
directory: one shim per concrete compiler and one marker per live group. The
composer (:mod:`buildlimits.request_composer`) installs the first and decides
how a request is wrapped; the collector (:mod:`buildlimits.request_collector`)
reserves, reads and removes the second. :class:`RequestLabels` holds one of
each and offers the groups only the :class:`LabelSource` interface. Every
failure falls back to the counter window for that request with a closed reason;
nothing here can fail a build.
"""

import types
import typing as typ

from buildlimits.request_collector import MarkerCollector
from buildlimits.request_composer import ComposedLaunch, ShimComposer, Unlabelled
from buildlimits.request_fallbacks import FallbackCounter

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import AnyEvidence, RequestEvidence


class LabelSource(typ.Protocol):
    """What :class:`~buildlimits.groups.Groups` needs from request labelling."""

    @property
    def is_windowed(self) -> bool:
        """Whether requests can use counter-window evidence from this source."""
        ...

    @property
    def evidence(self) -> cabc.Mapping[str, int]:
        """Evidence channel counts, empty for shim sources."""
        ...

    @property
    def fallbacks(self) -> cabc.Mapping[str, int]:
        """Launches left to the counter window, by closed reason (read-only)."""
        ...

    def compose_and_reserve(
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        group_id: str | None,
        cwd: str,
        /,
    ) -> ComposedLaunch:
        """Compose one cached request and reserve the source's evidence.

        The result says whether the request is labelled; the caller records
        that on its own state.
        """
        ...

    def start(self) -> None:
        """Prepare source-specific filesystem state before the first request.

        The shim source creates its marker directory and deletes markers left
        by an earlier run. The kache source anchors its event tail only in
        ``start``. The
        composition root calls this method before composing any request.
        """
        ...

    def take(self, group_id: str, exit_: Exit | None, /) -> AnyEvidence | None:
        """Take the group's evidence once, or return ``None``.

        This is a command that can perform filesystem I/O and mutate source
        state. Shim sources read and delete the marker. Kache sources sample
        the event log, claim matched events and expire remembered requests.
        Each source collects a group's evidence at most once.
        """
        ...

    def discard(self, group_id: str, /) -> None:
        """Forget a group that never ran."""


class NoLabels:
    """The label source for every mode that does not label per request."""

    def __init__(self) -> None:
        """Start with no fallbacks, since nothing is ever composed.

        The one shared instance serves every group, so the empty tally is a
        read-only view that no caller can use to gather state.
        """
        self.evidence: cabc.Mapping[str, int] = types.MappingProxyType({})
        self.fallbacks: cabc.Mapping[str, int] = types.MappingProxyType({})

    @property
    def is_windowed(self) -> bool:
        """Use counter-window evidence because this source labels no request."""
        return True

    def compose_and_reserve(  # ruff: ignore[unused-self]  # protocol member; pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        _group_id: str | None,
        _cwd: str,
        /,
    ) -> ComposedLaunch:
        """Leave the request exactly as the caller sent it, reserving nothing.

        Returns
        -------
        ComposedLaunch
            The unchanged argv and environment, unlabelled.
        """
        return Unlabelled(tuple(argv), dict(env))

    def start(self) -> None:
        """Do nothing: there is no marker directory to prepare."""

    def take(  # ruff: ignore[unused-self] - protocol member.  # pylint: disable=useless-return
        self, _group_id: str, _exit: Exit | None
    ) -> RequestEvidence | None:
        """Report that no group has evidence.

        Returns
        -------
        RequestEvidence | None
            Always ``None``.
        """
        return None

    def discard(self, _group_id: str) -> None:
        """Do nothing: no state was kept for the group."""


NO_LABELS = NoLabels()


class RequestLabels:
    """Per-request evidence for cached groups composed through a shim.

    The :class:`LabelSource` the groups use. It holds the two units that do the
    work, a :class:`~buildlimits.request_composer.ShimComposer` that decides
    how a request is wrapped and a
    :class:`~buildlimits.request_collector.MarkerCollector` that owns the
    markers, and offers only what the groups call: :meth:`start`, :meth:`take`
    and :meth:`discard` are the collector's own methods, and
    :meth:`compose_and_reserve` adds the group guard. They share one
    :class:`~buildlimits.request_fallbacks.FallbackCounter`, which a test or a
    later unit may inject.
    """

    take: cabc.Callable[[str, Exit | None], RequestEvidence | None]
    discard: cabc.Callable[[str], None]
    start: cabc.Callable[[], None]

    def __init__(
        self,
        runtime_dir: Path,
        process_id: int,
        *,
        fallbacks: FallbackCounter | None = None,
    ) -> None:
        """Name the shim root and marker directory under ``runtime_dir``.

        ``process_id`` is the supervisor's own, as its groups use it.

        Construction touches nothing on disk; call :meth:`start` before the
        first request is composed.
        """
        self._counter = FallbackCounter() if fallbacks is None else fallbacks
        self._collector = MarkerCollector(runtime_dir / "markers", process_id)
        self._composer = ShimComposer(
            runtime_dir / "shims", self._collector, self._counter
        )
        # The collector's own methods, offered as they are: a forwarding method
        # would add a frame and no behaviour.
        self.start = self._collector.start
        self.take = self._collector.take
        self.discard = self._collector.discard

    @property
    def is_windowed(self) -> bool:
        """Allow the counter window for each request the shim cannot label."""
        return True

    @property
    def evidence(self) -> cabc.Mapping[str, int]:
        """Evidence channel counts, empty for shim sources."""
        return types.MappingProxyType({})

    @property
    def fallbacks(self) -> cabc.Mapping[str, int]:
        """Launches left to the counter window, by closed reason (a live view).

        The view follows every later count but cannot be written through.
        """
        return types.MappingProxyType(self._counter.counts)

    def compose_and_reserve(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # the request's own four parts.
        self,
        argv: cabc.Sequence[str],
        env: cabc.Mapping[str, str],
        group_id: str | None,
        cwd: str,
        /,
    ) -> ComposedLaunch:
        """Install the shim and reserve the marker for one cached request.

        A launch with no group has nowhere to report, so it is left as sent.

        Returns
        -------
        ComposedLaunch
            The labelled composition, or the request unchanged.
        """
        if group_id is None:
            return Unlabelled(tuple(argv), dict(env))
        return self._composer.compose_and_reserve(argv, env, group_id, cwd)
