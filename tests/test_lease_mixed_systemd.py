"""Exercise supported legacy launcher and cleaner rollout combinations.

Both rust-cleanup checkouts and explicit host acceptance are required. The
matrix uses isolated disposable target trees and the external user manager.
"""

import contextlib
import dataclasses as dc
import os
import subprocess
import sys
import typing as typ
from pathlib import Path

import pytest
from harness_processes import own_process
from systemd_harness import Harness, systemd_user_marks, wait_for
from test_lease_custody_systemd import (
    _PINNED_RUST_CLEANUP_REVISION,
    _assert_matching_lease_launcher,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_OLD_RUST_CLEANUP_REVISION = "089e79547e2e78707fc9a27dcc1867e7cf24d269"
_OLD_LAUNCHER = os.environ.get("BUILD_LIMITS_LEASE_LEGACY_LAUNCHER")
_NEW_LAUNCHER = os.environ.get("BUILD_LIMITS_LEASE_LAUNCHER")
_WRITER_SCRIPT = """from pathlib import Path
import time

Path("writing").touch()
deadline = time.monotonic() + 40
while not Path("done").exists() and time.monotonic() < deadline:
    time.sleep(0.1)
assert Path("done").exists()
assert Path("target/build.o").is_file()
"""
_CLEANER_BOOTSTRAP = """
import importlib
import sys
from pathlib import Path

private_root = Path(sys.argv[1]).resolve(strict=True)
workspace_arg = Path(sys.argv[2])
assert not workspace_arg.is_symlink(), "workspace must not be a symlink"
workspace = workspace_arg.resolve(strict=True)
assert workspace.parent == private_root, "workspace must stay below pytest tmp_path"
phase = sys.argv[3]

checkout = Path(sys.prefix).parent
sys.path.insert(0, str(checkout / "tests"))
workflow = importlib.import_module("test_lease_workflow")
support = importlib.import_module("test_lease_workflow_support")

if phase == "prepare":
    workflow._workflow_fixture(workspace)
else:
    assert phase in {"held", "released"}, f"unknown cleanup phase: {phase}"
    scan = workspace / "fixture"
    assert not scan.is_symlink() and scan.is_dir(), "fixture must be private"
    assert not any(path.is_symlink() for path in scan.rglob("*")), (
        "fixture must not contain symlinks"
    )
    outcome = support.run_sweep(
        scan,
        support.SweepOptions(
            workspace / "state/rust-cleanup/leases",
            workspace / "state/state.json",
        ),
    )
    assert not (scan / "control/target").exists(), "control target must be reclaimed"
    if phase == "held":
        workflow._assert_lease_held_receipted(
            workspace / "state/state.json", scan / "leased"
        )
        assert (scan / "leased/target/build.o").is_file(), (
            "active target must remain protected"
        )
    else:
        assert not (scan / "leased/target").exists() and outcome.deleted == 1, (
            "released target must be reclaimed"
        )
    print(phase, outcome.deleted, outcome.protection_reasons, flush=True)
"""
pytestmark = [
    *systemd_user_marks("needs the public user manager"),
    pytest.mark.skipif(
        not _OLD_LAUNCHER
        or not _NEW_LAUNCHER
        or os.environ.get("BUILD_LIMITS_HOST_ACCEPTANCE") != "1",
        reason="requires both pinned launchers and explicit host acceptance",
    ),
]


@dc.dataclass(frozen=True, slots=True)
class LeaseMatrixCase:
    """Keep one launcher's disposable workspace and cleaner paired together."""

    launcher: Path
    cleaner_checkout: Path
    private_root: Path
    workspace: Path
    project: Path
    writer: Path


@pytest.fixture(scope="module")
def matching_lease_launchers() -> dict[str, Path]:
    """Verify the explicit old and new editable launcher installations."""
    assert _OLD_LAUNCHER and _NEW_LAUNCHER, "both pinned launchers are required"
    old_checkout = _assert_matching_lease_launcher(
        _OLD_LAUNCHER, expected_revision=_OLD_RUST_CLEANUP_REVISION
    )
    new_checkout = _assert_matching_lease_launcher(
        _NEW_LAUNCHER, expected_revision=_PINNED_RUST_CLEANUP_REVISION
    )
    return {"old": old_checkout, "new": new_checkout}


def _run_cleaner(
    checkout: Path, private_root: Path, workspace: Path, phase: str
) -> subprocess.CompletedProcess[str]:
    """Run one cleaner phase through the selected checkout's interpreter."""
    assert not workspace.is_symlink(), "acceptance workspace must not be a symlink"
    assert workspace.resolve(strict=True).parent == private_root.resolve(strict=True), (
        "acceptance workspace must be a direct child of pytest tmp_path"
    )
    interpreter = checkout / ".venv" / "bin" / "python"
    return subprocess.run(
        [
            str(interpreter),
            "-I",
            "-c",
            _CLEANER_BOOTSTRAP,
            str(private_root),
            str(workspace),
            phase,
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )


def _assert_cleaner_succeeds(
    checkout: Path, private_root: Path, workspace: Path, phase: str
) -> None:
    """Require the selected cleaner to complete the expected phase."""
    completed = _run_cleaner(checkout, private_root, workspace, phase)
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


@contextlib.contextmanager
def _launch_writer(
    case: LeaseMatrixCase, adapter: Path, env: dict[str, str], *, strict: bool
) -> cabc.Generator[subprocess.Popen[bytes]]:
    """Run the selected launcher with process-group cleanup on failure."""
    flags = ["--lease-handoff", "v1"] if strict else []
    command = [
        str(case.launcher),
        *flags,
        "--",
        str(adapter),
        sys.executable,
        "-c",
        _WRITER_SCRIPT,
    ]
    with (
        subprocess.Popen(
            command,
            cwd=case.project,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process,
        contextlib.ExitStack() as owned,
    ):
        yield own_process(owned, process)


def _assert_old_launcher_refuses_strict_mode(
    case: LeaseMatrixCase,
    adapter: Path,
    env: dict[str, str],
) -> None:
    """Require the old launcher to refuse strict mode before starting work."""
    with _launch_writer(case, adapter, env, strict=True) as rejected:
        stdout, stderr = rejected.communicate(timeout=20)
    assert rejected.returncode != 0, (stdout, stderr)
    assert not case.writer.exists(), "strict refusal precedes writer start"


def _assert_legacy_writer_stays_protected(
    harness: Harness,
    env: dict[str, str],
    case: LeaseMatrixCase,
) -> None:
    """Keep the active target protected until the legacy writer exits."""
    with _launch_writer(case, harness.adapter, env, strict=False) as process:
        try:
            assert wait_for(
                lambda: case.writer.exists() or process.poll() is not None, timeout=20
            ), harness.journal()
            assert case.writer.exists(), (process.returncode, harness.journal())
            _assert_cleaner_succeeds(
                case.cleaner_checkout,
                case.private_root,
                case.workspace,
                "held",
            )
        finally:
            (case.project / "done").touch()
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)


@pytest.mark.parametrize(
    ("launcher_name", "cleaner_name"),
    [("new", "old"), ("old", "new"), ("old", "old")],
    ids=["new-launcher-old-cleaner", "old-launcher-new-cleaner", "both-old"],
)
def test_legacy_rollout_preserves_held_targets_until_writer_exits(
    tmp_path: Path,
    matching_lease_launchers: dict[str, Path],
    launcher_name: str,
    cleaner_name: str,
) -> None:
    """Protect a live target, reclaim control, then reclaim the target."""
    launcher_value = _OLD_LAUNCHER if launcher_name == "old" else _NEW_LAUNCHER
    assert launcher_value, "the selected launcher is configured"
    launcher = Path(launcher_value)
    cleaner_checkout = matching_lease_launchers[cleaner_name]
    workspace = tmp_path / f"{launcher_name}-{cleaner_name}"
    workspace.mkdir()
    _assert_cleaner_succeeds(cleaner_checkout, tmp_path, workspace, "prepare")
    project = workspace / "fixture" / "leased"
    writer = project / "writing"
    case = LeaseMatrixCase(
        launcher,
        cleaner_checkout,
        tmp_path,
        workspace,
        project,
        writer,
    )

    with contextlib.closing(Harness(1)) as harness:
        harness.start()
        env = {
            **harness.env,
            "CARGO_TARGET_DIR": str(project / "target"),
            "XDG_STATE_HOME": str(workspace / "state"),
        }
        if launcher_name == "old":
            _assert_old_launcher_refuses_strict_mode(case, harness.adapter, env)
        _assert_legacy_writer_stays_protected(harness, env, case)

    _assert_cleaner_succeeds(cleaner_checkout, tmp_path, workspace, "released")
