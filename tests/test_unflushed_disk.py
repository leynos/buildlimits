"""The fixture and start-up hook that keep tests off the host's disk flush."""

import os
import subprocess
import sys

from archive_cli_helpers import unflushed_environment

# No process holds this many descriptors, so a real flush of it fails with EBADF.
_UNOPENED = 1 << 20
_PROBE = f"import os\nos.fsync({_UNOPENED})\n"


def _probe(environment: dict[str, str]) -> int:
    """Run a fresh interpreter that flushes an unopened descriptor.

    Returns
    -------
    int
        Zero when the flush returned, non-zero when the kernel refused it.
    """
    finished = subprocess.run(
        [sys.executable, "-c", _PROBE],
        env=environment,
        check=False,
        capture_output=True,
        timeout=60,
    )
    return finished.returncode


def test_fsync_does_not_reach_the_disk_in_a_test() -> None:
    """A descriptor the kernel would refuse to flush is accepted unflushed."""
    assert os.fsync(_UNOPENED) is None, "the patched call accepts any descriptor"


def test_a_launched_process_flushes_for_real_unless_it_is_hooked() -> None:
    """Only a process given the hook directory skips the flush."""
    assert _probe(dict(os.environ)) != 0, "a plain interpreter still flushes"
    assert _probe(unflushed_environment()) == 0, "the hooked one does not"
