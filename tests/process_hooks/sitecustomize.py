"""Start-up hook for the interpreters the archive tests launch.

``tests/conftest.py`` makes ``os.fsync`` a no-op inside the test process, but a
command the tests launch as a separate process starts a fresh interpreter that
would flush for real. Putting this directory on that process's ``PYTHONPATH``
(``archive_cli_helpers.unflushed_environment``) applies the same rule to it:
Python imports a ``sitecustomize`` module at start-up, before any test code.

The hook also parks a run at its own archive lock when the test asks, which is
how ``archive_lock_barrier`` holds a real run while a second one starts. Both
signals are files, so neither side polls a clock or a process table.
"""

import os
import pathlib
import time
import typing as typ


def _skip_flush(_descriptor: object) -> None:
    """Return at once, as ``os.fsync`` does in the test process."""


def _park_at_the_archive_lock(held: pathlib.Path, release: pathlib.Path) -> None:
    """Make the archive lock announce itself, then wait for ``release``."""
    # Imported here so an interpreter that is not asked to park pays nothing.
    from buildlimits import outcome_archive_lock

    enter = outcome_archive_lock.ArchiveLock.__enter__

    def enter_and_wait(self: outcome_archive_lock.ArchiveLock) -> object:
        """Take the lock, announce it and keep it until the test releases.

        Returns
        -------
        object
            The held lock, as ``ArchiveLock.__enter__`` returns it.
        """
        taken = enter(self)
        held.touch()
        while not release.exists():
            time.sleep(0.005)
        return taken

    outcome_archive_lock.ArchiveLock.__enter__ = typ.cast("typ.Any", enter_and_wait)


# The cast is the type checker's only way to accept replacing a library
# function, which is the point of this hook.
os.fsync = typ.cast("typ.Any", _skip_flush)

if "BUILDLIMITS_TEST_LOCK_HELD" in os.environ:
    _park_at_the_archive_lock(
        pathlib.Path(os.environ["BUILDLIMITS_TEST_LOCK_HELD"]),
        pathlib.Path(os.environ["BUILDLIMITS_TEST_LOCK_RELEASE"]),
    )
