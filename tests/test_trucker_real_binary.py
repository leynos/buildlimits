"""Opt-in process-placement checks against the real Trucker binary.

The unit suites script Trucker's process model, which proves the adapter reads
what the release documents but not that the release places its compiler and
helpers there. These checks close that gap with the pinned release, a real
systemd scope and a compiler slow enough to observe:

- the compiler's parent is the Trucker wrapper and both share the scope;
- the automatic collection helper the wrapper starts stays in that scope;
- cancelling the scope leaves no process behind;
- a scope that survives its client is drained by the supervisor's start-up
  helper exactly as a scope left by a crashed supervisor would be.

The scope is the test's own, named as the supervisor names its scopes, so the
start-up drain recognizes it. See ``docs/adrs/adr-0014-trucker-cache-backend.md``.
"""

import contextlib
import dataclasses as dc
import subprocess
import threading
import typing as typ
import uuid
from pathlib import Path

import pytest
from harness_processes import wait_for
from harness_units import systemd_user_marks
from trucker_cargo import make_repository, settle, store_log
from trucker_host import (
    require_supported_toolchain,
    trucker_binary,
    trucker_host_marks,
)
from trucker_probe import (
    Hold,
    cargo_arguments,
    create_store_entries,
    wait_for_compiler,
    write_signalling_compiler,
    write_slow_compiler,
)
from trucker_scope import (
    SCOPE_SLICE_STEM,
    abort_scope,
    cgroup_of,
    end_scope,
    private_environment,
    scope_directory,
    scope_slice,
    start_scope,
    terminate_scope,
    wait_for_empty,
    wait_for_gone,
)
from trucker_watchers import CollectionIdentity, watch_gc_helpers

from buildlimits import cgroups, startup

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = [
    *trucker_host_marks(),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(600),
]

#: Enough empty entries that an automatic collection has visible work. The
#: helper is short-lived; this is what makes its control group observable.
_STORE_ENTRIES = 30_000

#: The bounded handshake that keeps the wrapper alive while placement is read.
_PLACEMENT_SECONDS = 30.0

#: The wait before a killed client is assumed to have left its scope behind.
_ABANDON_SECONDS = 0.3


@dc.dataclass(slots=True)
class _ScopeRun:
    """The parts of one real-Trucker scope a check observes.

    Attributes
    ----------
    scope : subprocess.Popen[bytes]
        The ``systemd-run`` client.
    probe : Path
        The directory the compiler records itself in.
    cache_home : Path
        The store's XDG cache home.
    record : dict[str, str] | None
        The compiler's record, once it has started.
    """

    scope: subprocess.Popen[bytes]
    probe: Path
    cache_home: Path
    record: dict[str, str] | None = None


def _crate(tmp_path: Path) -> tuple[Path, Path]:
    """Write the repository and target directory a direct rustc request uses.

    Returns
    -------
    tuple[Path, Path]
        The source file and the output directory.
    """
    repository = make_repository(tmp_path)
    source = repository / "src" / "main.rs"
    out_dir = tmp_path / "target" / "debug" / "deps"
    out_dir.mkdir(parents=True)
    (tmp_path / "target" / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii"
    )
    # A source written in the last second is not stored: Trucker passes it
    # through and replaces itself with the compiler, which would hide the
    # wrapper's own process. Aging it makes the request a real cached miss.
    settle()
    return source, out_dir


def _tag() -> str:
    """Return a short identifier for one scope and slice."""
    return uuid.uuid4().hex[:8]


@dc.dataclass(frozen=True, slots=True)
class _ScopeOptions:
    """The optional facts one isolated Trucker scope is built with.

    Attributes
    ----------
    entries : int
        Empty store entries to create before the first compile.
    tag : str | None
        The scope and slice identifier, or a fresh one.
    slice_unit : str | None
        A private slice to place the scope under.
    release : bool
        Whether the caller releases the compiler through ``probe/release``.
    """

    entries: int = 0
    tag: str | None = None
    slice_unit: str | None = None
    release: bool = False


#: The options for a scope that only needs its compiler observed.
_NO_SCOPE_OPTIONS = _ScopeOptions()


@contextlib.contextmanager
def _running_scope(
    tmp_path: Path,
    *,
    hold_seconds: float,
    options: _ScopeOptions = _NO_SCOPE_OPTIONS,
) -> cabc.Generator[tuple[_ScopeRun, str]]:
    """Start one isolated Trucker scope and tear it down afterwards.

    Parameters
    ----------
    tmp_path : Path
        The test's private directory.
    hold_seconds : float
        The longest the compiler waits before delegating.
    options : _ScopeOptions
        The store entries, identifiers and release handshake for this scope.

    Yields
    ------
    tuple[_ScopeRun, str]
        The scope's observable parts and its unit name.
    """
    rustc, _cargo = require_supported_toolchain()
    trucker = trucker_binary()
    source, out_dir = _crate(tmp_path)
    cache_home = tmp_path / "cache"
    if options.entries:
        create_store_entries(cache_home, options.entries)
    probe = tmp_path / "probe"
    probe.mkdir()
    compiler = write_slow_compiler(
        tmp_path / "slow-rustc",
        rustc,
        probe,
        Hold(hold_seconds, probe / "release" if options.release else None),
    )
    env = private_environment(tmp_path)
    tag = options.tag or _tag()
    unit = f"buildlimits-trucker-{tag}"
    argv = (trucker, str(compiler), *cargo_arguments(source, out_dir, "probe"))
    run = _ScopeRun(
        start_scope(unit, argv, env, slice_unit=options.slice_unit),
        probe,
        cache_home,
    )
    try:
        yield run, unit
    finally:
        abort_scope(
            run.scope,
            None if run.record is None else run.record["cgroup"],
            unit,
        )


def _record(run: _ScopeRun) -> dict[str, str]:
    """Wait for the scope's compiler and retain its record."""
    run.record = wait_for_compiler(run.probe)
    return run.record


def test_real_trucker_keeps_compiler_and_gc_helper_in_the_scope(
    tmp_path: Path,
) -> None:
    """The miss compiler and the collection helper both stay in the scope."""
    stop = threading.Event()
    sightings: dict[int, str] = {}
    watcher = watch_gc_helpers(
        stop,
        sightings,
        cgroup_of,
        CollectionIdentity(Path(trucker_binary()).resolve(), tmp_path / "cache"),
    )
    try:
        with _running_scope(
            tmp_path,
            hold_seconds=_PLACEMENT_SECONDS,
            options=_ScopeOptions(entries=_STORE_ENTRIES, release=True),
        ) as (run, unit):
            record = _record(run)
            assert record["cgroup"] == cgroup_of(record["ppid"]), (
                "the compiler's parent must be the wrapper and share its control "
                f"group; parent {cgroup_of(record['ppid'])!r}; "
                f"store {store_log(run.cache_home)!r}"
            )
            assert unit in record["cgroup"], (
                f"the wrapper ran outside the scope it was given: {record['cgroup']}"
            )
            # Release the handshake only after placement has been read, so a
            # loaded host cannot let the wrapper exit first.
            (run.probe / "release").write_text("go\n", encoding="ascii")
            status, output = end_scope(run.scope)
            assert status == 0, output
            # The collection helper outlives the wrapper, so the scope is not
            # empty when the client returns. Waiting for it keeps the watcher
            # armed for the whole collection window.
            wait_for_empty(record["cgroup"])
    finally:
        stop.set()
        watcher.join(timeout=5)

    misplaced = [pid for pid, line in sightings.items() if line != record["cgroup"]]
    assert not misplaced, (
        "collection helpers ran outside the admitted scope: "
        f"{misplaced}; store log: {store_log(run.cache_home)}"
    )
    helpers = [pid for pid, line in sightings.items() if line == record["cgroup"]]
    if not helpers:
        pytest.fail(
            "the collection helper was not observed, so its placement is "
            f"unverified: {sightings}; store log: {store_log(run.cache_home)}",
            pytrace=False,
        )


def test_a_signalled_compiler_is_a_failure_and_is_not_retried(
    tmp_path: Path,
) -> None:
    """A compiler killed by a signal fails once; Trucker reports exit 1.

    Trucker 1.0.1 maps a signalled compiler to exit status 1 rather than
    propagating the signal. buildlimits receives that non-zero result and
    adds no retry of its own. The pinned release is measured here so the
    limitation is evidence, not an assumption.
    """
    rustc, _cargo = require_supported_toolchain()
    trucker = trucker_binary()
    source, out_dir = _crate(tmp_path)
    probe = tmp_path / "probe"
    probe.mkdir()
    compiler = write_signalling_compiler(tmp_path / "signalling-rustc", rustc, probe)
    env = private_environment(tmp_path)
    unit = f"buildlimits-trucker-{_tag()}"
    argv = (trucker, str(compiler), *cargo_arguments(source, out_dir, "probe"))
    scope = start_scope(unit, argv, env)
    try:
        status, output = end_scope(scope)
    finally:
        abort_scope(scope, None, unit)

    assert status == 1, (status, output)
    invocations = (probe / "invocations").read_text(encoding="ascii").splitlines()
    assert invocations == ["invoked"], (
        f"the compiler must run once with no retry: {invocations}"
    )


def test_real_trucker_scope_cancellation_leaves_no_processes(
    tmp_path: Path,
) -> None:
    """Killing the scope ends the wrapper and the compiler together."""
    with _running_scope(tmp_path, hold_seconds=60.0) as (run, _unit):
        record = _record(run)
        directory = scope_directory(record["cgroup"])
        assert cgroups.is_populated(directory), "the compiler was observed"
        terminate_scope(record["cgroup"])
        end_scope(run.scope)
        assert wait_for(lambda: not cgroups.is_populated(directory), timeout=10), (
            "the cancelled scope still holds a process"
        )


def test_start_up_drains_a_surviving_real_trucker_scope(
    tmp_path: Path,
) -> None:
    """A scope whose client died is found and emptied by the restart barrier."""
    tag = _tag()
    slice_unit = f"{SCOPE_SLICE_STEM}-{tag}.slice"
    with _running_scope(
        tmp_path,
        hold_seconds=60.0,
        options=_ScopeOptions(tag=tag, slice_unit=slice_unit),
    ) as (run, _unit):
        record = _record(run)
        run.scope.kill()
        run.scope.wait(timeout=30)
        # The wrapper is the systemd-run client; the compiler survives it, as a
        # compiler survives a supervisor crash until the next start-up drains
        # the slice.
        wait_for_gone([int(record["ppid"])])
        directory = scope_directory(record["cgroup"])
        assert cgroups.is_populated(directory), (
            "the compiler must survive the client for the restart check"
        )

        drained = startup.drain_slice(scope_slice(record["cgroup"]), timeout=10.0)
        assert drained >= 1, "the start-up drain found no surviving scope"
        assert not cgroups.is_populated(directory), (
            "the start-up drain left the surviving scope populated"
        )
