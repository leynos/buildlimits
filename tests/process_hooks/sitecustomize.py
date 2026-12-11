"""Start-up hook that keeps a test-spawned interpreter off the disk flush.

``tests/conftest.py`` makes ``os.fsync`` a no-op inside the test process, but a
command the tests launch as a separate process starts a fresh interpreter that
would flush for real. Putting this directory on that process's ``PYTHONPATH``
(``archive_cli_helpers.unflushed_environment``) applies the same rule to it:
Python imports a ``sitecustomize`` module at start-up, before any test code.
"""

import os


def _skip_flush(_descriptor: object) -> None:
    """Return at once, as ``os.fsync`` does in the test process."""


# ``setattr`` states that this deliberately replaces a standard-library
# function; a plain assignment is rejected by the type checker for that reason.
setattr(os, "fsync", _skip_flush)  # ruff: ignore[set-attr-with-constant]
