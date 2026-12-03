"""Opt-in read-ahead placement check on a clone-capable filesystem.

Trucker starts its read-ahead helper only when a hit restores libraries that
the store holds as clones, so this check needs a caller-supplied XFS or Btrfs
directory: set ``TRUCKER_REFLINK_DIR``. The check verifies the clone capability
first and skips otherwise, as it does on an ext4-only host.

The fixture builds a library crate with a large static, stores it on a cold
miss, removes the target directory, and restores it on a hit. A watcher records
every ``trucker`` process carrying ``TRUCKER_READ``. A read-ahead helper that
runs outside the hit group's scope fails the check. Cancellation and restart
follow the group's scope-emptiness rule; the helper is a plain child of the
wrapper, so it is covered by the same scope check.
"""

import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import pytest
from harness_processes import wait_for
from harness_units import systemd_user_marks
from trucker_cargo import (
    build_offline,
    cargo_environment,
    fixture_outcomes,
    make_repository,
    settle,
    start_trucker_harness,
    store_log,
)
from trucker_host import (
    require_supported_toolchain,
    trucker_binary,
    trucker_host_marks,
)
from trucker_scope import cgroup_of
from trucker_watchers import ReadAheadIdentity, watch_read_ahead_helpers

from buildlimits import cgroups

pytestmark = [
    *trucker_host_marks(),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(900),
]

#: A library large enough that its restore keeps the reader observable.
_BIG_BYTES = 32 * 1024 * 1024

_LIBRARY_MANIFEST = (
    '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2021"\n\n'
    '[lib]\nname = "fixture"\npath = "src/lib.rs"\ncrate-type = ["rlib"]\n'
)


def _reflink_directory() -> Path:
    """Return a caller-supplied directory that really supports clones.

    Returns
    -------
    Path
        The verified clone-capable directory.
    """
    configured = os.environ.get("TRUCKER_REFLINK_DIR")
    if not configured:
        pytest.skip("TRUCKER_REFLINK_DIR is unset; a reflink host is required")
    root = Path(configured)
    if not root.is_dir():
        pytest.skip("TRUCKER_REFLINK_DIR is not a directory")
    source = root / f"clone-probe-{uuid.uuid4().hex}"
    destination = source.with_name(f"{source.name}-copy")
    source.write_bytes(b"x" * 4096)
    try:
        completed = subprocess.run(
            ["cp", "--reflink=always", str(source), str(destination)],
            check=False,
            capture_output=True,
            timeout=30,
        )
    finally:
        source.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
    if completed.returncode != 0:
        pytest.skip("TRUCKER_REFLINK_DIR does not support reflinks")
    return root


def test_a_restored_library_read_ahead_helper_stays_in_the_scope(
    tmp_path: Path,
) -> None:
    """A hit's read-ahead helper runs in the hit group's admitted scope."""
    reflink = _reflink_directory()
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    work = reflink / f"read-ahead-{uuid.uuid4().hex}"
    work.mkdir()
    cache_home = work / "cache"
    harness = None
    try:
        repository = make_repository(work)
        (repository / "Cargo.toml").write_text(_LIBRARY_MANIFEST, encoding="utf-8")
        (repository / "src" / "main.rs").unlink()
        (repository / "src" / "lib.rs").write_text(
            f"pub static BIG: [u8; {_BIG_BYTES}] = [7; {_BIG_BYTES}];\n"
            "pub fn value() -> u32 { 1 }\n",
            encoding="utf-8",
        )
        settle()
        harness, cargo_home = start_trucker_harness(work, trucker, cache_home)
        environment = cargo_environment(harness, rustc, cargo, cargo_home)

        build_offline(cargo, repository, environment)
        assert fixture_outcomes(store_log(cache_home))[-1].startswith("miss"), (
            "the cold build must store the library"
        )
        shutil.rmtree(repository / "target")

        stop = threading.Event()
        sightings: dict[int, str] = {}
        watcher = watch_read_ahead_helpers(
            stop,
            sightings,
            cgroup_of,
            ReadAheadIdentity(Path(trucker).resolve()),
        )
        try:
            build_offline(cargo, repository, environment)
        finally:
            stop.set()
            watcher.join(timeout=5)

        assert "hit" in fixture_outcomes(store_log(cache_home)), (
            f"the restore must be a hit: {fixture_outcomes(store_log(cache_home))}"
        )
        assert sightings, (
            "the read-ahead helper was not observed, so its placement is "
            f"unverified: {store_log(cache_home)}"
        )
        assert wait_for(lambda: harness.status()["held"] == 0), harness.journal()
        for line in sightings.values():
            path = cgroups.parse_unified_path(line)
            assert path is not None, line
            assert cgroups.is_scope_name(path.name), path
            assert path.parent.name == harness.compilers_slice, path
    finally:
        if harness is not None:
            harness.close()
        shutil.rmtree(work, ignore_errors=True)
