"""Restore canonical distribution bytes from PyPI through a bounded client.

PypiRestorer translates the published inventory entry and local filename into
the download command. release_commands validates the downloaded digest before
the recovery policy can select provenance or publish any missing assets.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result
    from scripts.release_store import ArtefactStore

from scripts.release_commands import download_pypi_file

if typ.TYPE_CHECKING:
    from scripts.release_assets import PypiFile


@dc.dataclass(frozen=True, slots=True)
class PypiRestorer:
    """Canonical restoration, e.g. replace a wheel from its PyPI entry."""

    runner: cabc.Callable[..., Result]
    store: ArtefactStore

    def restore_pypi(self, entry: PypiFile, path: str) -> None:
        """Restore canonical bytes, e.g. replace a differing local wheel."""
        download_pypi_file(entry, self.store.path(path), runner=self.runner)
