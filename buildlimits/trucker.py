"""The Trucker backend: an in-scope crate cache whose helpers stay in scope.

Trucker is a ``RUSTC_WRAPPER`` that restores compiled crates from a store
shared by every worktree on a machine. Its invocation is
``trucker <compiler> <args...>``: the wrapper starts the supplied compiler
itself, so a cache miss runs as a descendant of the wrapper inside the
compiler group's own scope, exactly as kache's does.

That one fact gives the backend its shape. No accepted work can outlive the
group, so a Trucker group returns its token when its scope empties and never
enters ``SERVER_DRAIN``, the start-up quiesce or the recovery transaction.
Trucker has no daemon for the supervisor to own, and the helpers it starts
from the admitted wrapper inherit the scope: a garbage-collection helper is
started in a new Unix process group but not a new control group, and the
restoration read-ahead helper is a plain child. Both therefore die with the
scope, and a token cannot return while either still runs. Trucker also
installs stand-ins for eligible third-party build scripts; Cargo runs those
later outside the compiler group, so a collection they start belongs to
Cargo's process tree rather than to the group and carries no admitted
compilation.

The store is ``$XDG_CACHE_HOME/trucker``, or ``$HOME/.cache/trucker`` when the
variable is unset. The inspected release has no ``TRUCKER_CACHE_DIR`` or
``TRUCKER_DIR`` setting, so the cache home is the supported interface: the
supervisor resolves it once, health checks the store under it, and every
admitted group is given that same home as ``XDG_CACHE_HOME``. Setting it for a
build also changes where the compiler and its children look for caches of
their own, which the users' guide records.

Health is deliberately not a statistics or version probe. Trucker's
``stats`` command reads the whole log, and the inspected command dispatch
provides neither ``stats --json`` nor a version command. The probe therefore
runs the client with no arguments, which the supported revision answers with
its usage text and status 2 without touching the store, and checks that text
before accepting the binary. A probe that does not answer that way, a client
that cannot be resolved, and a store that cannot be written each fail health
with a bounded stage, so the build compiles directly and the supervisor's
journal names which part of the contract failed.

Caching requires Rust and Cargo 1.100 or later; an older compiler runs
untouched. The store and the build's target directory must share a filesystem;
Trucker compiles uncached and says so when they do not. Both are upstream
passthrough decisions, not failures buildlimits may retry.

See ``docs/adrs/adr-0014-trucker-cache-backend.md``.
"""

import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - a fixed argument vector, never a shell.
import typing as typ

from buildlimits import cache_paths
from buildlimits.cache_backend import CacheError
from buildlimits.cache_paths import STATUS_TIMEOUT_SECONDS

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

#: The store directory Trucker appends to the XDG cache home.
STORE_DIRECTORY = "trucker"

#: The status the supported revision exits with when asked for usage.
USAGE_STATUS = 2

#: The first line of that usage text. It is pinned so that a binary which
#: merely exits 2, or a version whose command surface has moved, is not
#: mistaken for a usable Trucker.
USAGE_MARKER = "usage: RUSTC_WRAPPER=trucker"

#: Variables Trucker sets for its own helpers. A caller that leaked either one
#: into a build would turn the wrapper into a reader or a linker, so the health
#: probe runs without them.
INTERNAL_VARIABLES = frozenset({"TRUCKER_READ", "TRUCKER_LINKER"})

# ``STATUS_TIMEOUT_SECONDS`` is shared with kache through ``cache_paths``: both
# probes run on every admission cycle and must not hold the supervisor open.

#: The bounded stages a failed health probe reports. The supervisor journals
#: the stage through its ordinary cache-fault path, so an operator can tell a
#: missing client from an unwritable store without reading free-form messages.
type HealthStage = typ.Literal[
    "client_unresolved",
    "store_unresolved",
    "store_unwritable",
    "usage_mismatch",
    "probe_timeout",
    "probe_failed",
]


class TruckerHealthError(CacheError):
    """Trucker cannot serve, with the bounded stage that failed.

    Attributes
    ----------
    stage : HealthStage
        Which part of the health contract failed: the client did not resolve,
        the cache home or its store could not be named or written, the client
        answered with the wrong usage, or the probe timed out or could not run.
    """

    def __init__(self, stage: HealthStage) -> None:
        """Record the stage and the operator-facing line the supervisor logs."""
        super().__init__(f"trucker is unavailable ({stage})")
        self.stage = stage


@dc.dataclass(frozen=True, slots=True)
class Trucker:
    """The Trucker backend, as seen by the supervisor.

    Parameters
    ----------
    executable : str
        The client that composes a cached group. It may be an absolute path or
        a bare name, which is resolved once on the supervisor's own ``PATH``
        when the adapter is built, so health and composition share the same
        file rather than each searching again.
    cache_home : Path or None
        The XDG cache home exported to every admitted group. Trucker's store
        is ``<cache_home>/trucker``. ``None`` resolves the home from the
        supervisor's ``$XDG_CACHE_HOME`` or ``$HOME/.cache`` and pins that
        value into every group, so health and the build cannot select
        different stores.

    Attributes
    ----------
    name : str
        Always ``trucker``, for the journal and status wording.
    in_scope_work : bool
        Always ``True``: Trucker runs the compiler as a child of the wrapper
        inside the group's scope.
    may_start_unowned_daemon : bool
        Always ``False``: Trucker has no daemon start path, and the helpers it
        starts remain children of the group's own scope.
    resolved_executable : str or None
        The file the configured client resolved to when the adapter was built,
        or ``None`` when nothing runnable matched.
    resolved_cache_home : Path or None
        The cache home resolved when the adapter was built. A configured home
        wins; otherwise the supervisor's ``$XDG_CACHE_HOME`` or
        ``$HOME/.cache`` is used. ``None`` means health cannot name a store.
    """

    executable: str = "trucker"
    cache_home: Path | None = None

    name: str = dc.field(init=False, default="trucker")
    in_scope_work: bool = dc.field(init=False, default=True)
    may_start_unowned_daemon: bool = dc.field(init=False, default=False)
    resolved_executable: str | None = dc.field(init=False, default=None)
    resolved_cache_home: Path | None = dc.field(init=False, default=None)

    def __post_init__(self) -> None:
        """Resolve the client and default cache home once for this adapter."""
        object.__setattr__(
            self, "resolved_executable", cache_paths.resolved_client(self.executable)
        )
        object.__setattr__(
            self,
            "resolved_cache_home",
            cache_paths.xdg_cache_home(self.cache_home, os.environ),
        )

    def _client(self) -> str | None:
        """Return the resolved client, retrying while none resolved.

        A client installed after the supervisor started is picked up by the
        next health poll. Once a file resolves, that path is retained, so a
        later ``PATH`` change cannot switch the file composition runs.

        Returns
        -------
        str or None
            The resolved client, or ``None`` while nothing runnable matches.
        """
        if self.resolved_executable is None:
            object.__setattr__(
                self,
                "resolved_executable",
                cache_paths.resolved_client(self.executable),
            )
        return self.resolved_executable

    def compose(
        self, argv: tuple[str, ...], env: cabc.Mapping[str, str]
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Compose a compiler invocation with Trucker.

        The caller's argument vector has already had any leading cache layer
        stripped, so a caller that wrapped the compiler itself cannot produce
        ``trucker trucker rustc``. A workspace wrapper stays in place: Trucker
        wraps the wrapper, which then runs the compiler.

        A bare name is written out as the absolute path health resolved, so the
        group runs the file that was probed. Otherwise the launch would search
        the requesting build's ``PATH``, which can differ from the
        supervisor's and would make the health answer describe a different
        executable.

        The group's ``XDG_CACHE_HOME`` is the home health resolved, so the
        build writes the store that was checked. ``TRUCKER_CACHE_SIZE`` and
        every other public ``TRUCKER_*`` setting are forwarded unchanged; the
        other supported caches' operational variables and Trucker's own
        internal helper variables are dropped.

        Parameters
        ----------
        argv : tuple[str, ...]
            The bare compiler invocation, or a wrapper followed by it.
        env : Mapping[str, str]
            The requesting client's environment.

        Returns
        -------
        tuple[tuple[str, ...], dict[str, str]]
            The invocation prefixed with the Trucker client, and the
            environment with the probed cache home and no ``SCCACHE_*`` or
            ``KACHE_*`` variables.

        Examples
        --------
        >>> from pathlib import Path
        >>> cache = Trucker("/b/trucker", cache_home=Path("/c"))
        >>> cache.compose(("/t/rustc", "-vV"), {})[0]
        ('/b/trucker', '/t/rustc', '-vV')
        >>> cache.compose(("/t/clippy-driver", "/t/rustc"), {})[0][:2]
        ('/b/trucker', '/t/clippy-driver')
        >>> cache.compose(("/t/rustc",), {})[1]["XDG_CACHE_HOME"]
        '/c'
        """
        composed_argv, composed = cache_paths.compose_client(
            self._client() or self.executable,
            argv,
            env,
            drop_prefixes=("SCCACHE_", "KACHE_"),
        )
        # These are internal to Trucker's own helpers: a caller that leaked
        # either one would make the launched wrapper act as a reader or a
        # linker instead of a compiler. Public TRUCKER_* settings, including
        # TRUCKER_CACHE_SIZE, are still forwarded.
        composed = cache_paths.environment_without(composed, INTERNAL_VARIABLES)
        home = self.resolved_cache_home
        if home is not None:
            # The group must write the store health checked; otherwise the
            # probe verifies one cache home while builds fill another.
            composed["XDG_CACHE_HOME"] = str(home)
        return composed_argv, composed

    def store_dir(self) -> Path | None:
        """Return the store health checks and every group writes.

        Returns
        -------
        Path or None
            ``<cache_home>/trucker``, or ``None`` when no absolute cache home
            could be resolved when the adapter was built.
        """
        home = self.resolved_cache_home
        return None if home is None else home / STORE_DIRECTORY

    def fallback_notice(self) -> str:  # ruff: ignore[no-self-use] - protocol member.
        """Explain an uncached group that the configuration meant to cache.

        Trucker has no managed server, so the notice names Trucker itself
        rather than a service the supervisor owns. It is true of every health
        failure: a missing client, a client that cannot answer its usage path,
        and an unusable store all leave the build uncached.

        Returns
        -------
        str
            The line for the build's standard error.
        """
        return "trucker is unavailable; compiling without the cache"

    def is_reachable(self) -> bool:
        """Check that Trucker, its store and its executable are usable now.

        Health has three parts, all of which must hold before a group is
        composed: the client resolves, the store health checks is writable or
        creatable, and the client answers with the supported usage text. The
        last part proves that the configured file can run and presents the
        command surface this backend was written against; it does not identify
        a release, because the inspected dispatch has no version command.

        A failure is raised rather than returned, because the supervisor's
        ordinary cache-fault path journals the exception message and the build
        still compiles directly. The bounded stage in that message is what
        tells an operator whether the client, the store or the probe failed.

        Returns
        -------
        bool
            ``True`` when all three parts hold.

        Raises
        ------
        TruckerHealthError
            Naming the first part of the contract that failed.

        Examples
        --------
        >>> try:
        ...     Trucker("/nonexistent/trucker").is_reachable()
        ... except TruckerHealthError as error:
        ...     error.stage
        'client_unresolved'
        """
        client = self._client()
        if client is None:
            raise TruckerHealthError("client_unresolved")
        store = self.store_dir()
        if store is None:
            # Health cannot name a store to pin into the group, so it must not
            # approve composition.
            raise TruckerHealthError("store_unresolved")
        if not cache_paths.is_writable(store):
            raise TruckerHealthError("store_unwritable")
        _require_usage(client)
        return True


def _probe_environment() -> dict[str, str]:
    """Return the environment the usage probe runs with.

    Returns
    -------
    dict[str, str]
        The supervisor's environment without Trucker's internal helper
        variables.
    """
    return cache_paths.environment_without(os.environ, INTERNAL_VARIABLES)


def _run_usage_probe(client: str) -> subprocess.CompletedProcess[str]:
    """Run the bounded usage probe and translate execution faults to stages.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The client's completed invocation, whatever its status.

    Raises
    ------
    TruckerHealthError
        With ``probe_timeout`` when the client does not answer in time, or
        ``probe_failed`` when it cannot be run at all.
    """
    try:
        return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argument vector.
            [client],
            capture_output=True,
            text=True,
            # Undecodable output must arrive as a string the marker test
            # rejects, not as a UnicodeDecodeError that faults the tick.
            errors="replace",
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=STATUS_TIMEOUT_SECONDS,
            env=_probe_environment(),
        )
    except subprocess.TimeoutExpired as error:
        raise TruckerHealthError("probe_timeout") from error
    except OSError as error:
        raise TruckerHealthError("probe_failed") from error


def _require_usage(client: str) -> None:
    """Run the bounded usage probe and require its answer.

    Parameters
    ----------
    client : str
        The resolved client, as :func:`buildlimits.cache_paths.resolved_client`
        returned it, so the probe runs the same file the group will.

    Raises
    ------
    TruckerHealthError
        With ``usage_mismatch`` when the client answers with the wrong status
        or text, ``probe_timeout`` when it does not answer in time, or
        ``probe_failed`` when it cannot be run at all.
    """
    finished = _run_usage_probe(client)
    if finished.returncode != USAGE_STATUS or USAGE_MARKER not in finished.stderr:
        raise TruckerHealthError("usage_mismatch")
