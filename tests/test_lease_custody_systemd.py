"""Qualify RFC 0004 custody against real compiler scopes and a pinned launcher.

BUILD_LIMITS_LEASE_LAUNCHER selects the clean rust-cleanup checkout pinned to
9b436615f719b1033151b6b0b7280dda69bd2fc0. Tests also require a public user
manager and explicit host acceptance. The suite probes launcher identity,
producer death, supervisor loss, surviving compiler locks and final drain
against the buildlimits adapter and group custody boundaries.
"""

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import typing as typ
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest
from harness_processes import kill_group, own_process
from restart_world import RestartWorld, stopping
from systemd_harness import Harness, listening, systemd_user_marks, wait_for

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_LAUNCHER = os.environ.get("BUILD_LIMITS_LEASE_LAUNCHER")
_PINNED_RUST_CLEANUP_REVISION = "9b436615f719b1033151b6b0b7280dda69bd2fc0"
pytestmark = [
    *systemd_user_marks("needs the public user manager"),
    pytest.mark.skipif(not _LAUNCHER, reason="requires the matching v1 launcher"),
]


def _assert_matching_lease_launcher(launcher: str, *, expected_revision: str) -> Path:
    """Require the launcher to come from the pinned clean editable checkout."""
    configured_launcher = Path(launcher)
    assert configured_launcher.is_absolute(), "lease launcher must be absolute"
    installed_launcher = configured_launcher.resolve(strict=True)
    assert installed_launcher.name == "rust-cleanup-lease", (
        "configured executable must be rust-cleanup-lease"
    )
    virtual_environment = installed_launcher.parent.parent
    checkout = virtual_environment.parent
    assert installed_launcher == (checkout / ".venv" / "bin" / "rust-cleanup-lease"), (
        "lease launcher must be installed in the checkout's .venv"
    )
    interpreter = installed_launcher.parent / "python"
    shebang = installed_launcher.read_text(encoding="utf-8").splitlines()[0]
    assert shebang.startswith("#!"), "installed launcher must have a Python shebang"
    assert Path(shebang[2:]).absolute() == interpreter.absolute(), (
        "launcher must use the checkout's virtual environment"
    )

    revision = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert revision == expected_revision, (
        "rust-cleanup checkout does not match the pinned lease protocol revision"
    )
    status = subprocess.run(
        ["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert not status.strip(), "rust-cleanup checkout must be clean"

    installed_metadata = subprocess.run(
        [
            str(interpreter),
            "-c",
            (
                "import importlib.metadata as m, json; "
                "d = m.distribution('rust-cleanup'); "
                "print(json.dumps({'direct_url': d.read_text('direct_url.json'), "
                "'entry_points': [e.value for e in d.entry_points "
                "if e.name == 'rust-cleanup-lease']}))"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    metadata = json.loads(installed_metadata)
    direct_url = metadata["direct_url"]
    assert direct_url is not None, "rust-cleanup must be installed from its checkout"
    source_url = json.loads(direct_url)
    assert source_url["dir_info"].get("editable") is True, (
        "rust-cleanup must be installed as an editable checkout"
    )
    parsed_source_url = urlparse(source_url["url"])
    assert parsed_source_url.scheme == "file", (
        "rust-cleanup editable source must be a local checkout"
    )
    source_path = Path(unquote(parsed_source_url.path)).resolve()
    assert source_path == checkout, "launcher metadata must point to its own checkout"
    assert metadata["entry_points"] == ["rust_cleanup.lease_launcher:main"], (
        "installed launcher must use the rust-cleanup lease entry point"
    )
    return checkout


@pytest.fixture(scope="module")
def matching_lease_launcher() -> str:
    """Validate the explicitly selected launcher before running real scopes."""
    assert _LAUNCHER, "launcher is selected explicitly"
    _assert_matching_lease_launcher(
        _LAUNCHER, expected_revision=_PINNED_RUST_CLEANUP_REVISION
    )
    return _LAUNCHER


def test_launcher_revision_check_rejects_a_mismatched_checkout(
    matching_lease_launcher: str,
) -> None:
    """The cross-project test rejects any launcher outside its pinned revision."""
    with pytest.raises(AssertionError, match="does not match the pinned"):
        _assert_matching_lease_launcher(
            matching_lease_launcher, expected_revision="0" * 40
        )


def _assert_protected(root: Path, *, queued: bool = False) -> None:
    """Probe producer locks before arm and persistent fences after arm."""
    pattern = "*.lock" if queued else "*.pending"
    markers = tuple(root.rglob(pattern))
    assert markers, f"expected protected registry entries matching {pattern}"
    for marker in markers:
        with marker.open("rb") as cleaner, pytest.raises(BlockingIOError):
            fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _released(root: Path) -> bool:
    """Fence removal can precede the custodian closing its last descriptor."""
    if any(root.rglob("*.pending")):
        return False
    locks = tuple(root.rglob("*.lock"))
    try:
        for lock in locks:
            with lock.open("rb") as cleaner:
                fcntl.flock(cleaner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return bool(locks)


@pytest.mark.parametrize("loss", ["none", "supervisor", "adapter", "drain"])
def test_real_custodian_blocks_cleanup_until_scope_drain(
    tmp_path: Path, loss: str, matching_lease_launcher: str
) -> None:
    """Probe the real registry lock before and after the writer exits."""
    target = tmp_path / "target"
    target.mkdir()
    with contextlib.closing(Harness(2, cached=loss == "drain")) as harness:
        harness.start()
        env = {
            **harness.env,
            "CARGO_TARGET_DIR": str(target),
            "XDG_STATE_HOME": str(tmp_path),
        }
        script = (
            "from pathlib import Path\n"
            "import time\n"
            "import os\n"
            "import signal\n"
            # Disconnect requests termination. Keep the scope populated during
            # the grace period so the probe actually observes custody.
            f"if {loss == 'adapter'}:\n"
            "    signal.signal(signal.SIGTERM, lambda *_: Path('cancelled').touch())\n"
            "Path('writer.pid').write_text(str(os.getpid()))\n"
            "Path('writer.pid').rename('writing')\n"
            "for _ in range(600):\n"
            "    if Path('done').exists(): break\n"
            "    time.sleep(0.1)\n"
        )
        argv = [
            matching_lease_launcher,
            "--lease-handoff",
            "v1",
            "--",
            str(harness.adapter),
            sys.executable,
            "-c",
            script,
        ]
        with subprocess.Popen(argv, cwd=tmp_path, env=env) as process:
            try:
                assert wait_for(
                    lambda: (
                        (tmp_path / "writing").exists() or process.poll() is not None
                    )
                ), "the writer starts or the launcher exits"
                assert (tmp_path / "writing").exists(), "writer must reach its scope"
                if loss == "drain":
                    _drain_unrelated(harness, tmp_path)
                if loss == "supervisor":
                    harness.kill_supervisor()
                _assert_protected(tmp_path)
                if loss == "adapter":
                    writer = int((tmp_path / "writing").read_text())
                    os.kill(writer, 0)
                    process.kill()
                    process.wait(timeout=30)
                    assert wait_for((tmp_path / "cancelled").exists), (
                        "adapter loss must signal the live writer"
                    )
                    os.kill(writer, 0)
                    _assert_protected(tmp_path)
            finally:
                (tmp_path / "done").touch()
            code = process.wait(timeout=30)
            assert (code == 0) == (loss in {"none", "drain"}), (
                "only an intact run returns success"
            )
            assert wait_for(lambda: _released(tmp_path)), "all fences and locks retire"


def _drain_unrelated(harness: Harness, root: Path) -> None:
    """Return one detached token while the strictly leased writer stays alive."""
    assert harness.server_children() == 0, "strict work never enters the cache"
    release = harness.work / "release"
    script = f"while [ ! -e {release} ]; do sleep 0.1; done"
    with contextlib.ExitStack() as stack:
        other = own_process(stack, harness.compile(script))
        stack.callback(release.touch)
        assert wait_for(lambda: harness.server_children() == 1), "ordinary cache work"
        kill_group(other)
        other.wait(timeout=30)
        assert wait_for(lambda: bool(harness.read_metric_events("request_finished"))), (
            "the supervisor observed cancellation"
        )
        assert harness.server_children() == 1, "the cancelled request left a writer"
        assert harness.status()["held"] == 2, "both tokens are accounted"
        _assert_protected(root)
        release.touch()
        assert wait_for(lambda: harness.status()["held"] == 1), "detached slot returns"
        _assert_protected(root)


@contextlib.contextmanager
def _queued_strict_writer(
    harness: Harness, tmp_path: Path, launcher: str
) -> cabc.Generator[tuple[subprocess.Popen[bytes], Path]]:
    """Start a strict writer whose launch is observable if the queue releases it."""
    marker = tmp_path / "strict-writer-started"
    script = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    env = {
        **harness.env,
        "CARGO_TARGET_DIR": str(tmp_path / "target"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    with (
        subprocess.Popen(
            [
                launcher,
                "--lease-handoff",
                "v1",
                "--",
                str(harness.adapter),
                sys.executable,
                "-c",
                script,
            ],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process,
        contextlib.ExitStack() as owned,
    ):
        yield own_process(owned, process), marker


def _start_blocking_holder(
    harness: Harness, root: Path
) -> tuple[subprocess.Popen[bytes], Path]:
    """Occupy the only admission slot until the test releases its marker."""
    release = root / "release-holder"
    script = f"while [ ! -e {release} ]; do sleep 0.1; done"
    return harness.compile(script, cwd=root), release


def _cancel_while_blocked(harness: Harness, queued: subprocess.Popen[bytes]) -> None:
    """Wait for the supervisor to consume cancellation before releasing the slot."""
    queued.terminate()
    queued.communicate(timeout=30)
    assert queued.returncode != 0, "cancellation ends the strict request"
    assert wait_for(lambda: not harness.status()["queued"], timeout=20), (
        "the supervisor must retire the cancelled queue entry"
    )
    assert harness.status()["held"] == 1, "the original holder still owns the slot"


@pytest.mark.parametrize("ending", ["cancel", "restart"], ids=["cancel", "restart"])
def test_queued_strict_request_ends_without_starting_or_leaking_work(
    tmp_path: Path, matching_lease_launcher: str, ending: str
) -> None:
    """Cancel or restart a queued strict request without starting its writer."""
    with contextlib.ExitStack() as stack:
        harness = stack.enter_context(contextlib.closing(Harness(1)))
        world = RestartWorld()
        stack.callback(world.close)
        harness.start()
        holder, release = _start_blocking_holder(harness, tmp_path)
        try:
            assert wait_for(lambda: harness.status()["held"] == 1), harness.journal()
            queued, writer = stack.enter_context(
                _queued_strict_writer(harness, tmp_path, matching_lease_launcher)
            )
            assert wait_for(lambda: bool(harness.status()["queued"]), timeout=20), (
                harness.journal(),
                harness.status(),
            )
            assert queued.poll() is None, (
                "the strict request is still waiting for its slot"
            )
            assert not writer.exists(), "a queued strict request has not started work"
            _assert_protected(tmp_path, queued=True)

            if ending == "cancel":
                _cancel_while_blocked(harness, queued)
            else:
                restart = world.restart(harness)
                assert wait_for(lambda: stopping(harness), timeout=15), (
                    harness.journal()
                )
                release.touch()
                stdout, stderr = restart.communicate(timeout=90)
                assert restart.returncode == 0, (stdout, stderr)
                assert wait_for(lambda: listening(harness.runtime)), harness.journal()
                _, request_error = queued.communicate(timeout=30)
                assert queued.returncode != 0, (
                    "restart refuses its one-shot strict request",
                    request_error,
                )
                assert b"refused: restarting" in request_error.lower(), request_error

            release.touch()
            assert holder.wait(timeout=30) == 0, (
                "the held request completed once released"
            )
            assert wait_for(lambda: _released(tmp_path)), harness.journal()
            later = own_process(stack, harness.compile("touch fresh", cwd=tmp_path))
            assert later.wait(timeout=30) == 0, harness.journal()
            assert (tmp_path / "fresh").exists(), "a later admission ran its writer"
            assert not writer.exists(), "the ended strict request must not replay"
        finally:
            release.touch()
            if holder.poll() is None:
                holder.terminate()
                holder.wait(timeout=30)
