"""Labelled compiles overlap across earlier completions (issue #107).

``test_request_label_concurrency`` holds every group at a start barrier, so
nothing ever compiles while another group ends. This test closes that gap: it
keeps at least four groups blocked inside the compiler, each already reported
by its shim as a compile, while earlier groups complete one by one and a new
group joins each time. The host is never quiet for a counter window to read.

Overlap is proved by rendezvous, not by timing. Each fake client announces on
a shared FIFO when it is inside its request, then blocks on its own FIFO until
the test releases it. A driver that ran requests one after another could not
satisfy the rendezvous and would fail on the arrival timeout.
"""

import collections.abc as cabc
import contextlib
import os
import select
import subprocess
from pathlib import Path

import pytest
from outcome_test_helpers import outcome_module
from test_request_label_concurrency import (
    _REQUESTS as _EIGHT_GROUPS,
)
from test_request_label_concurrency import (
    _install_fakes,
    _owned_children,
    _record_launch,
    _Request,
)

from buildlimits.effects import Exit

LIVE_DEPTH = 6
"""How many later groups are already started when one group completes."""

COMPILING_FLOOR = 4
"""The fewest other groups blocked inside the compiler when one completes."""

# Every group that completes while later groups exist has at least
# ``COMPILING_FLOOR`` compiles among the next ``LIVE_DEPTH`` requests, so four
# labelled compiles are running whenever any group ends. The groups that do not
# compile (hits, a failed probe, a bypassed shim) are spread among them.
_PLANS = (
    ("warm", "hit", "none"),
    ("cold", "miss", "none"),
    ("cold", "miss", "none"),
    ("bypass", "unattributed", "shim_unreported"),
    ("cold", "miss", "none"),
    ("cold", "miss", "none"),
    ("probefail", "failed", "none"),
    ("cold", "miss", "none"),
    ("coldfail", "failed", "none"),
    ("cold", "miss", "none"),
    ("warm", "hit", "none"),
    ("cold", "miss", "none"),
    ("cold", "miss", "none"),
    ("cold", "miss", "none"),
)
_REQUESTS = tuple(
    _Request(f"g{number}", plan, result, reason)
    for number, (plan, result, reason) in enumerate(_PLANS, start=1)
)
_COMPILING_PLANS = frozenset({"cold", "coldfail"})

ARRIVAL_TIMEOUT_SECONDS = 30.0

# The same plans as the concurrency test, but every one ends by waiting for the
# test: a hit or failed probe waits in the client, a compile waits inside the
# compiler after the shim has reported it.
_GATE = 'gate() { echo "$FAKE_GROUP" > "$FAKE_ARRIVED"; read -r _ < "$FAKE_GATE"; }\n'
_FAKE_SCCACHE = f"""#!/bin/sh
compiler=$1
shift
[ -z "$FAKE_LOCK" ] || {{ exec 9> "$FAKE_LOCK"; flock 9; }}
{_GATE}probe() {{ "$compiler" --crate-name x --emit dep-info -o /tmp/deps.d >/dev/null 2>&1; }}
case "$FAKE_PLAN" in
  bypass) gate; exit 0 ;;
  probefail) probe; gate; exit 1 ;;
esac
probe
"$compiler" --crate-name x --out-dir /o --print file-names >/dev/null 2>&1
case "$FAKE_PLAN" in
  cold) "$compiler" "$@" >/dev/null 2>&1; exit $? ;;
  coldfail) FAKE_COMPILER_STATUS=1 "$compiler" "$@" >/dev/null 2>&1; exit $? ;;
  *) gate; exit 0 ;;
esac
"""

# Hashing probes answer at once; the real compile is the call that waits.
_FAKE_RUSTC = f"""#!/bin/sh
{_GATE}case "$*" in
  *--print*|*--emit*) ;;
  *) gate ;;
esac
exit "${{FAKE_COMPILER_STATUS:-0}}"
"""


class _Rendezvous:
    """The arrival FIFO and one release FIFO per group, held open by the test."""

    def __init__(self, root: Path) -> None:
        """Create the arrival FIFO and keep both of its ends open."""
        self.arrived_path = root / "arrived"
        os.mkfifo(self.arrived_path)
        # Read-write so that neither a client's open nor ours can block.
        self._arrived = os.open(self.arrived_path, os.O_RDWR | os.O_NONBLOCK)
        self._root = root
        self._gates: dict[str, int] = {}
        self._seen: set[str] = set()

    def gate_for(self, group_id: str) -> Path:
        """Create and hold open the release FIFO for ``group_id``."""
        path = self._root / f"gate-{group_id}"
        os.mkfifo(path)
        self._gates[group_id] = os.open(path, os.O_RDWR)
        return path

    def wait_for_arrival(self, group_id: str) -> None:
        """Block until ``group_id`` is inside its request, or fail on timeout."""
        while group_id not in self._seen:
            ready, _, _ = select.select(
                [self._arrived], [], [], ARRIVAL_TIMEOUT_SECONDS
            )
            if not ready:
                pytest.fail(
                    f"{group_id} never reached its request: the groups did not "
                    "overlap, which a serial supervisor would produce"
                )
            self._seen.update(os.read(self._arrived, 4096).decode().split())

    def release(self, group_id: str) -> None:
        """Let ``group_id`` finish its request."""
        os.write(self._gates[group_id], b"go\n")

    def close(self) -> None:
        """Close every descriptor the test holds."""
        for descriptor in (self._arrived, *self._gates.values()):
            os.close(descriptor)


class _World:
    """The shared pieces of one overlapping run."""

    def __init__(self, root: Path, *, is_serial: bool = False) -> None:
        """Install the fake compiler and client and start the label source.

        ``is_serial`` makes every client take one lock for its whole request,
        which is what a supervisor that compiled one request at a time looks
        like to the rendezvous.
        """
        self.is_serial = is_serial
        self.lock = root / "serial.lock"
        self.recorder = outcome_module("outcome_recorder")
        self.rustc, self.backend, self.labels = _install_fakes(
            root, sccache_source=_FAKE_SCCACHE, rustc_source=_FAKE_RUSTC
        )
        self.rendezvous = _Rendezvous(root)
        self.state = self.recorder.Idle()
        self.markers: dict[str, Path] = {}

    def start(self, index: int, children: dict[str, subprocess.Popen[bytes]]) -> None:
        """Compose, record and start request ``index``, then wait for it to arrive."""
        request = _REQUESTS[index]
        argv = (str(self.rustc), "--crate-name", "serde", "--out-dir", f"/o/{index}")
        plan = self.labels.compose_and_reserve(
            argv, {"PATH": os.environ["PATH"]}, request.group_id, "/"
        )
        assert plan.is_labelled, "every request is composed with its shim"
        composed, env = self.backend.compose(plan.argv, plan.env)
        env |= {
            "FAKE_PLAN": request.plan,
            "FAKE_GROUP": request.group_id,
            "FAKE_ARRIVED": str(self.rendezvous.arrived_path),
            "FAKE_GATE": str(self.rendezvous.gate_for(request.group_id)),
        }
        if self.is_serial:
            env["FAKE_LOCK"] = str(self.lock)
        self.markers[request.group_id] = Path(env["BUILD_LIMITS_REQUEST_MARKER"])
        self.state = _record_launch(self.recorder, self.state, request.group_id, index)
        children[request.group_id] = subprocess.Popen(  # pylint: disable=consider-using-with  # owned by _owned_children.
            list(composed), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL
        )
        self.rendezvous.wait_for_arrival(request.group_id)

    def finish(self, index: int, child: subprocess.Popen[bytes]) -> tuple[str, str]:
        """Release request ``index``, end its group and return its label."""
        request = _REQUESTS[index]
        self.rendezvous.release(request.group_id)
        code = child.wait(timeout=30)
        evidence = self.labels.take(request.group_id, Exit(code=code))
        self.state, output = self.recorder.advance(
            self.state,
            self.recorder.Ended(
                request.group_id, is_clean=True, now=100.0 + index, evidence=evidence
            ),
        )
        (event,) = output.events
        return event.cache_result, event.outcome_reason


@contextlib.contextmanager
def _world(tmp_path: Path, *, is_serial: bool = False) -> cabc.Generator[_World]:
    """Yield a world and close its FIFOs afterwards."""
    world = _World(tmp_path, is_serial=is_serial)
    try:
        yield world
    finally:
        world.rendezvous.close()


def _is_in_compiler(world: _World, group_id: str) -> bool:
    """Say whether ``group_id``'s shim has reported a compile, so it is blocked there.

    A compiling group arrives at its gate inside the compiler, after the shim
    has written its ``compile`` line, so the marker and the arrival agree.
    """
    marker = world.markers[group_id]
    return marker.exists() and "compile" in marker.read_text(encoding="utf-8")


def _drive(
    world: _World, children: dict[str, subprocess.Popen[bytes]]
) -> dict[str, tuple[str, str]]:
    """Keep four compiles blocked while each group completes and another joins.

    Returns
    -------
    dict[str, tuple[str, str]]
        Each group's ``(cache_result, outcome_reason)``.
    """
    outcomes: dict[str, tuple[str, str]] = {}
    live: list[str] = []
    for index in range(LIVE_DEPTH):
        world.start(index, children)
        live.append(_REQUESTS[index].group_id)
    for index, request in enumerate(_REQUESTS):
        joining = index + LIVE_DEPTH
        if joining < len(_REQUESTS):
            world.start(joining, children)
            live.append(_REQUESTS[joining].group_id)
            compiling = [
                group_id
                for group_id in live
                if group_id != request.group_id and _is_in_compiler(world, group_id)
            ]
            assert len(compiling) >= COMPILING_FLOOR, (
                "completing one group still leaves four compiles blocked",
                request.group_id,
                compiling,
            )
        # A bypassed shim leaves no marker, which is the case under test.
        has_compiled = _is_in_compiler(world, request.group_id)
        assert has_compiled is (request.plan in _COMPILING_PLANS), (
            f"{request.group_id} was reported mid-request as its plan implies"
        )
        outcomes[request.group_id] = world.finish(index, children[request.group_id])
        live.remove(request.group_id)
    return outcomes


def test_labels_stay_correct_while_compiles_overlap_across_completions(
    tmp_path: Path,
) -> None:
    """Each of fourteen groups is labelled by its own marker, with four compiles live."""
    with _world(tmp_path) as world, _owned_children() as children:
        outcomes = _drive(world, children)

    assert outcomes == {
        request.group_id: (request.result, request.reason) for request in _REQUESTS
    }, outcomes


def _assert_drive_fails(
    tmp_path: Path, error: type[BaseException], match: str, *, is_serial: bool = False
) -> None:
    """Drive a world that must break the overlap, and expect ``error``."""
    with (
        _world(tmp_path, is_serial=is_serial) as world,
        _owned_children() as children,
        pytest.raises(error, match=match),
    ):
        _drive(world, children)


def test_the_rendezvous_rejects_requests_that_compile_one_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: serial compilation cannot satisfy the overlap."""
    monkeypatch.setattr(f"{__name__}.ARRIVAL_TIMEOUT_SECONDS", 2.0)

    _assert_drive_fails(
        tmp_path, pytest.fail.Exception, "did not overlap", is_serial=True
    )


def test_the_drive_rejects_an_arrangement_with_fewer_than_four_compiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: the eight-group plans never keep four compiles blocked.

    Only three of those eight groups compile, so overlapping them proves
    nothing about compiles that run across other groups' completions.
    """
    monkeypatch.setattr(f"{__name__}._REQUESTS", _EIGHT_GROUPS)

    _assert_drive_fails(tmp_path, AssertionError, "four compiles blocked")
