"""The package-cache scenario's own measurements, checked without Cargo.

Two harness defects were found in review of issue #115. The measured Cargo
commands inherited settings the preparation step drops, and a waiter's
duration took its end from a clock read after the holder had finished. These
tests pin both fixes with plain processes and plain dictionaries, so a host
without Cargo or a systemd user manager still judges them. Property tests
cover the harness's own invariants over generated inputs: which settings the
strip keeps, which probe the gate hands out next, and which probes
``park_probes`` releases.
"""

import contextlib
import dataclasses as dc
import fcntl
import json
import tempfile
import threading
import typing as typ
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from package_cache_probe_gate import LockSample, ParkedProbe, ProbeGate, sample_locks
from package_cache_scenario import (
    INHERITED_CARGO_SETTINGS,
    RUN_SECONDS,
    SampledProbe,
    park_probes,
    strip_inherited_settings,
)
from package_cache_timing import ExitClock, Timing

RIG_OWNED = ("CARGO_HOME", "CARGO_TARGET_DIR")
HOST_ONLY_SETTINGS = [n for n in INHERITED_CARGO_SETTINGS if n not in RIG_OWNED]
EXIT_WAIT_SECONDS = 30
"""Ceiling on waiting for a stamped exit; it only bounds a hung test."""


class _Process:
    """A process that exits when the test sets ``exited``, as a ``Popen`` would."""

    def __init__(self) -> None:
        """Start running."""
        self.exited = threading.Event()

    def wait(self) -> int:
        """Block until the test sets ``exited``.

        Returns
        -------
        int
            A zero status.
        """
        self.exited.wait()
        return 0


def test_the_exit_clock_ignores_a_late_observer() -> None:
    """The recorded exit time is the process's, not the moment someone looked."""
    process, now = _Process(), [10.0]
    exit_clock = ExitClock(process, lambda: now[0]).start()

    now[0] = 12.0
    process.exited.set()
    first = exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS)
    # A slow observer: the clock moves on long before anyone reads it again.
    now[0] = 500.0
    second = exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS)

    assert first == pytest.approx(12.0), "the exit was stamped when the process ended"
    assert second == first, "a later read returns the same recorded time"


def test_the_exit_clock_refuses_to_report_a_process_that_is_still_running() -> None:
    """Asking before the exit is an error, not a guess at the time."""
    process = _Process()
    exit_clock = ExitClock(process, lambda: 1.0).start()

    with pytest.raises(RuntimeError, match="had not exited"):
        exit_clock.ended_at(timeout=0)

    process.exited.set()
    assert exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS) == pytest.approx(1.0), (
        "and then it can"
    )


@pytest.mark.parametrize("name", HOST_ONLY_SETTINGS)
def test_inherited_cargo_settings_are_removed(name: str) -> None:
    """Every host-only setting the preparation step drops is dropped here too."""
    environment = {name: "inherited", "PATH": "/usr/bin"}

    assert name not in strip_inherited_settings(environment), (
        f"{name} would leak into the measured Cargo commands"
    )


def test_the_variables_the_rig_owns_survive_the_strip() -> None:
    """The rig sets its own Cargo home and target directory; they are kept."""
    environment = {
        "CARGO_HOME": "/rig/cargo-home",
        "CARGO_TARGET_DIR": "/rig/target",
        "CARGO_NET_OFFLINE": "true",
        "PATH": "/usr/bin",
    }

    assert strip_inherited_settings(environment) == {
        "CARGO_HOME": "/rig/cargo-home",
        "CARGO_TARGET_DIR": "/rig/target",
        "PATH": "/usr/bin",
    }, "only the host's own settings are dropped"


_NAMES = st.one_of(st.sampled_from(INHERITED_CARGO_SETTINGS), st.text(max_size=12))
_ENVIRONMENTS = st.dictionaries(_NAMES, st.text(max_size=12), max_size=12)


@given(_ENVIRONMENTS)
def test_the_strip_keeps_every_name_but_the_hosts_own(
    environment: dict[str, str],
) -> None:
    """Whatever the environment holds, only the host's Cargo settings go."""
    stripped = strip_inherited_settings(environment)

    dropped = set(HOST_ONLY_SETTINGS)
    assert set(stripped) == set(environment) - dropped, "exactly the host's settings"
    assert all(stripped[name] == environment[name] for name in stripped), (
        "every kept value is unchanged"
    )
    assert strip_inherited_settings(stripped) == stripped, "stripping is idempotent"


LOCK_FILES = (".package-cache", ".package-cache-mutate")


def _is_refused(path: Path) -> bool:
    """Try ``path`` as another process would; report whether it is refused."""
    with path.open("r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@pytest.mark.parametrize("held", [(), *((name,) for name in LOCK_FILES), LOCK_FILES])
@pytest.mark.parametrize("mode", [fcntl.LOCK_SH, fcntl.LOCK_EX], ids=["sh", "ex"])
def test_sampling_reports_the_locks_and_leaves_them_as_they_were(
    tmp_path: Path, held: tuple[str, ...], mode: int
) -> None:
    """A free lock is free again afterwards, and a held one is still held."""
    paths = [tmp_path / name for name in LOCK_FILES]
    for path in paths:
        path.write_bytes(b"cargo")
    with contextlib.ExitStack() as holders:
        for name in held:
            holder = holders.enter_context((tmp_path / name).open("r+b"))
            fcntl.flock(holder, mode)
        before = [path.stat() for path in paths]

        sample = sample_locks(tmp_path)

        assert sample == LockSample(*(name in held for name in LOCK_FILES)), held
        assert [_is_refused(path) for path in paths] == [
            name in held for name in LOCK_FILES
        ], "no lock was kept, and no holder lost one"
        after = [path.stat() for path in paths]
        assert [(s.st_ino, s.st_size, s.st_mtime_ns) for s in after] == [
            (s.st_ino, s.st_size, s.st_mtime_ns) for s in before
        ], "the lock files themselves were not changed"


def test_sampling_does_not_create_missing_lock_files(tmp_path: Path) -> None:
    """Before Cargo creates its lock files, sampling finds nothing held."""
    assert sample_locks(tmp_path) == LockSample(
        package_cache_held=False, package_cache_mutate_held=False
    ), "an absent file is not held"
    assert not list(tmp_path.iterdir()), "and it stays absent"


_PIDS = st.integers(min_value=1, max_value=2**22)
_OPERATIONS = st.lists(st.one_of(_PIDS, st.none()), max_size=40)


@given(_OPERATIONS)
def test_the_gate_hands_out_the_lowest_unseen_probe_and_never_repeats(
    operations: list[int | None],
) -> None:
    """A model of the parked set predicts every probe the gate returns.

    An integer parks a probe with that process id; ``None`` asks for the next.
    """
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        gate = ProbeGate.install(root / "gate", "python3")
        parked: set[int] = set()
        handed: list[int] = []
        for operation in operations:
            if operation is not None and operation not in parked:
                parked.add(operation)
                (root / "gate" / f"{operation}.json").write_text(
                    json.dumps(["rustc", "-vV"])
                )
            elif operation is None:
                waiting = parked - set(handed)
                probe = gate.take_probe()
                assert (probe.pid if probe else None) == min(waiting, default=None), (
                    "the lowest probe that has not been handed out, or none"
                )
                if probe is not None:
                    handed.append(probe.pid)
        assert len(handed) == len(set(handed)), "no probe is handed out twice"


@dc.dataclass(slots=True)
class _RunningCommand:
    """A command that is running while the gate still has arrivals to report."""

    gate: _ScriptedGate

    def poll(self) -> int | None:
        """Return ``None`` while arrivals remain, as a running process does."""
        return None if self.gate.arrivals else 0


@dc.dataclass(slots=True)
class _Observed:
    """The slice of ``ObservedProcess`` that ``park_probes`` reads."""

    process: _RunningCommand


class _ScriptedGate:
    """A gate that replays arrivals and records which probes it was told to run."""

    def __init__(self, arrivals: list[SampledProbe | None]) -> None:
        """Replay ``arrivals`` in order; ``None`` is an interval with no probe."""
        self.arrivals = list(arrivals)
        self.released: list[ParkedProbe] = []
        self._taken: list[SampledProbe] = []
        # Releasing is recording, so the list's own ``append`` is the method.
        self.release = self.released.append

    def take_probe(self) -> ParkedProbe | None:
        """Return the next scripted arrival."""
        arrival = self.arrivals.pop(0)
        if arrival is None:
            return None
        self._taken.append(arrival)
        return arrival.probe

    def sample(self) -> LockSample:
        """Return the locks scripted for the probe taken last."""
        taken = self._taken[-1]
        assert taken.probe not in self.released, "locks are sampled before release"
        return taken.locks


def _probe(pid: int, *, held: bool) -> SampledProbe:
    """Build a parked probe whose lock sample is ``held``.

    Returns
    -------
    SampledProbe
        A bare ``rustc -vV`` probe.
    """
    return SampledProbe(
        ParkedProbe(pid, ("rustc", "-vV")),
        LockSample(package_cache_held=held, package_cache_mutate_held=False),
    )


_ARRIVALS = st.lists(st.one_of(st.none(), st.booleans()), max_size=20).map(
    lambda marks: [
        None if mark is None else _probe(pid, held=mark)
        for pid, mark in enumerate(marks, start=1)
    ]
)


@given(arrivals=_ARRIVALS, uses_until=st.booleans())
def test_park_probes_releases_in_arrival_order_and_keeps_the_accepted_one(
    arrivals: list[SampledProbe | None], *, uses_until: bool
) -> None:
    """Every probe before the accepted one is released, in order; it is not."""
    gate = _ScriptedGate(arrivals)
    seen = [probe for probe in arrivals if probe is not None]
    accepted = next((p for p in seen if p.locks.package_cache_held), None)

    returned = park_probes(
        typ.cast("typ.Any", _Observed(_RunningCommand(gate))),
        typ.cast("typ.Any", gate),
        gate.sample,
        timing=Timing(lambda: 0.0, lambda _: None),
        until=(lambda sampled: sampled.locks.package_cache_held)
        if uses_until
        else None,
    )

    stop = seen.index(accepted) if uses_until and accepted is not None else None
    kept = seen if stop is None else seen[: stop + 1]
    assert returned == kept, "every probe seen, up to and including the accepted one"
    expected = kept if stop is None else seen[:stop]
    assert gate.released == [sampled.probe for sampled in expected], (
        "released in arrival order, and never the probe the caller keeps parked"
    )


def test_park_probes_gives_up_on_the_callers_clock(tmp_path: Path) -> None:
    """A probe that never parks costs the caller's time and no real wait."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        """Advance the clock instead of sleeping."""
        now[0] += seconds

    returned = park_probes(
        typ.cast("typ.Any", _Observed(_RunningCommand(_ScriptedGate([None])))),
        ProbeGate.install(tmp_path / "gate", "python3"),
        lambda: pytest.fail("no probe parked, so there is nothing to sample"),
        timing=Timing(lambda: now[0], sleep),
    )

    assert not returned, "no probe was seen"
    assert now[0] == pytest.approx(RUN_SECONDS, abs=1), "the loop ran to its deadline"
