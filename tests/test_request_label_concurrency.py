"""Concurrent groups are labelled correctly with no quiet point (issue #107).

The test is hermetic and independent of host timing. A fake ``sccache`` runs
the composed shim exactly as the real client and server do for each request
(two probes, and a compile only on a miss), and a pipe barrier holds every
group alive until all of them have started, so the host is provably never
quiet. Nothing here sleeps or races: each group blocks on a read that the test
releases only once every group exists.
"""

import collections.abc as cabc
import contextlib
import dataclasses as dc
import os
import subprocess
import typing as typ
from pathlib import Path

from outcome_test_helpers import cache_key, outcome_module
from rustc_query_support import temporary_executable

from buildlimits.effects import Exit
from buildlimits.outcome_recorder_types import LaunchPayload
from buildlimits.request_labels import RequestLabels
from buildlimits.sccache import ManagedSccache

if typ.TYPE_CHECKING:
    from types import ModuleType

    from buildlimits.outcome_recorder_types import RecorderState

# A fake sccache. FAKE_PLAN selects what sccache would have done:
#   warm    - cache hit: the two hashing probes only
#   cold    - cache miss: the probes, then the compile with the request's args
#   probefail - the hash-key stage fails: one probe, no compile, exit 1
#   bypass  - sccache never calls the compiler
_FAKE_SCCACHE = """#!/bin/sh
compiler=$1
shift
read -r _ || exit 1
case "$FAKE_PLAN" in
  bypass) exit 0 ;;
  probefail)
    "$compiler" --crate-name x --emit dep-info -o /tmp/deps.d >/dev/null 2>&1
    exit 1 ;;
esac
"$compiler" --crate-name x --emit dep-info -o /tmp/deps.d >/dev/null 2>&1
"$compiler" --crate-name x --out-dir /o --print file-names >/dev/null 2>&1
case "$FAKE_PLAN" in
  cold) "$compiler" "$@" >/dev/null 2>&1; exit $? ;;
  coldfail) FAKE_COMPILER_STATUS=1 "$compiler" "$@" >/dev/null 2>&1; exit $? ;;
  *) exit 0 ;;
esac
"""

_FAKE_RUSTC = """#!/bin/sh
exit "${FAKE_COMPILER_STATUS:-0}"
"""


@dc.dataclass(frozen=True, slots=True)
class _Request:
    """One concurrent group: its name, the fake sccache plan and the label."""

    group_id: str
    plan: str
    result: str
    reason: str = "none"


_REQUESTS = (
    _Request("g1", "warm", "hit"),
    _Request("g2", "cold", "miss"),
    _Request("g3", "warm", "hit"),
    _Request("g4", "cold", "miss"),
    _Request("g5", "warm", "hit"),
    _Request("g6", "coldfail", "failed"),
    _Request("g7", "probefail", "failed"),
    _Request("g8", "bypass", "unattributed", "shim_unreported"),
)


def _end_all(
    recorder: ModuleType,
    labels: RequestLabels,
    state: RecorderState,
    children: dict[str, subprocess.Popen[bytes]],
) -> dict[str, tuple[str, str]]:
    """End every group in order and return each group's (result, reason)."""
    outcomes: dict[str, tuple[str, str]] = {}
    for index, request in enumerate(_REQUESTS):
        code = children[request.group_id].wait(timeout=30)
        evidence = labels.take(request.group_id, Exit(code=code))
        state, output = recorder.advance(
            state,
            recorder.Ended(
                request.group_id,
                is_clean=True,
                now=100.0 + index,
                evidence=evidence,
            ),
        )
        (event,) = output.events
        outcomes[request.group_id] = (event.cache_result, event.outcome_reason)
    return outcomes


def _install_fakes(
    root: Path,
    *,
    sccache_source: str = _FAKE_SCCACHE,
    rustc_source: str = _FAKE_RUSTC,
) -> tuple[Path, ManagedSccache, RequestLabels]:
    """Install the fake compiler and client and start a label source under ``root``.

    Returns
    -------
    tuple[Path, ManagedSccache, RequestLabels]
        The fake ``rustc``, the backend that composes the fake client, and the
        started label source.
    """
    rustc = temporary_executable(root / "toolchain" / "bin" / "rustc", rustc_source)
    sccache = temporary_executable(root / "sccache", sccache_source)
    backend = ManagedSccache(
        "unit.service", root / "sccache.sock", executable=str(sccache)
    )
    labels = RequestLabels(root / "runtime", os.getpid())
    labels.start()
    return rustc, backend, labels


def _record_launch(
    recorder: ModuleType, state: RecorderState, group_id: str, index: int
) -> RecorderState:
    """Tell the recorder a request-labelled cached group was launched.

    Returns
    -------
    RecorderState
        The state after the launch.
    """
    state, _ = recorder.advance(
        state,
        recorder.Launched(
            group_id=group_id, is_cached=True, payload=_payload(), now=float(index)
        ),
    )
    return state


def _label_all(tmp_path: Path) -> dict[str, tuple[str, str]]:
    """Run every request concurrently and return each group's (result, reason)."""
    recorder = outcome_module("outcome_recorder")
    rustc, backend, labels = _install_fakes(tmp_path)
    read_end, write_end = os.pipe()
    state = recorder.Idle()
    with _owned_children() as children:
        try:
            for index, request in enumerate(_REQUESTS):
                argv = (str(rustc), "--crate-name", "serde", "--out-dir", f"/o/{index}")
                plan = labels.compose_and_reserve(
                    argv, {"PATH": os.environ["PATH"]}, request.group_id, "/"
                )
                assert plan.is_labelled, "every request is composed with its shim"
                composed, env = backend.compose(plan.argv, plan.env)
                env["FAKE_PLAN"] = request.plan
                state = _record_launch(recorder, state, request.group_id, index)
                # The barrier is the child's standard input: pass_fds would keep
                # the pipe at its own number, which the script cannot rely on.
                # Each child is registered the moment it exists.
                children[request.group_id] = subprocess.Popen(  # pylint: disable=consider-using-with  # owned by _owned_children.
                    list(composed), env=env, stdin=read_end, stdout=subprocess.DEVNULL
                )
            # Every group now exists and none has been released, so there was
            # never a moment at which no cached group was moving.
            assert len(children) == len(_REQUESTS), "all groups were admitted together"
            os.write(write_end, b"go\n" * len(_REQUESTS))
            return _end_all(recorder, labels, state, children)
        finally:
            os.close(read_end)
            os.close(write_end)


@contextlib.contextmanager
def _owned_children() -> cabc.Generator[dict[str, subprocess.Popen[bytes]]]:
    """Own every started child: kill and reap whatever is still running on exit."""
    children: dict[str, subprocess.Popen[bytes]] = {}
    try:
        yield children
    finally:
        for child in children.values():
            if child.poll() is None:
                child.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=10)


def _payload() -> LaunchPayload:
    """Build a request-labelled launch payload."""
    return LaunchPayload(
        key=cache_key(),
        origin="registry",
        parser_class="cacheable",
        supervisor_generation="test-generation",
        is_request_labelled=True,
    )


def test_concurrent_groups_are_labelled_correctly_without_a_quiet_point(
    tmp_path: Path,
) -> None:
    """Warm requests are hits, cold ones misses, and failures are neither.

    Eight groups are alive at once. Hits and misses of the *same crate name*
    are interleaved, which is exactly what defeats a counter window, and each
    still gets its own label from its own marker.
    """
    outcomes = _label_all(tmp_path)

    assert outcomes == {
        request.group_id: (request.result, request.reason) for request in _REQUESTS
    }, outcomes


def test_a_request_the_shim_never_saw_stays_unknown(tmp_path: Path) -> None:
    """A bypassed shim is never read as a hit."""
    outcomes = _label_all(tmp_path)

    assert outcomes["g8"] == ("unattributed", "shim_unreported"), outcomes["g8"]
