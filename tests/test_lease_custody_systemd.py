"""Exercise a matching producer against a private supervisor and real scopes."""

import contextlib
import fcntl
import os
import subprocess
import sys
import typing as typ

import pytest
from harness_processes import kill_group, own_process
from systemd_harness import Harness, systemd_user_marks, wait_for

if typ.TYPE_CHECKING:
    from pathlib import Path

_LAUNCHER = os.environ.get("BUILD_LIMITS_LEASE_LAUNCHER")
pytestmark = [
    *systemd_user_marks("needs the public user manager"),
    pytest.mark.skipif(not _LAUNCHER, reason="requires the matching v1 launcher"),
]


def _assert_protected(root: Path) -> None:
    """Every fenced inode must still exclude a cleaner."""
    markers = tuple(root.rglob("*.pending"))
    assert markers, "the custodian armed before release"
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
    tmp_path: Path, loss: str
) -> None:
    """Probe the real registry lock before and after the writer exits."""
    assert _LAUNCHER, "launcher is selected explicitly"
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
            "Path('writing').write_text(str(os.getpid()))\n"
            "for _ in range(600):\n"
            "    if Path('done').exists(): break\n"
            "    time.sleep(0.1)\n"
        )
        argv = [
            _LAUNCHER,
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
                    process.kill()
                    process.wait(timeout=30)
                    writer = int((tmp_path / "writing").read_text())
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
