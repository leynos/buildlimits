"""Persist local release artefacts without selecting publication policy.

ArtefactStore maps filenames onto distribution and evidence directories. It
provides streamed digests, replacement removal and local evidence discovery
to the independent client adapters and the recovery store port.
"""

import dataclasses as dc
from pathlib import Path

from scripts.release_assets import ReleaseAssetError
from scripts.release_files import sha256_file


@dc.dataclass(frozen=True, slots=True)
class ArtefactStore:
    """Local filename storage, e.g. ArtefactStore() resolves relative files."""

    distribution_directory: Path = Path()
    evidence_directory: Path = Path()

    def path(self, name: str) -> Path:
        """Resolve identity, e.g. a sigstore name uses the evidence directory.

        Returns
        -------
        Path
            Local adapter path for the named artefact.
        """
        directory = (
            self.evidence_directory
            if name.endswith(".sigstore.json")
            else self.distribution_directory
        )
        return directory / name

    def digest(self, path: str) -> str:
        """Read file identity, e.g. digest('wheel.whl') hashes its bytes.

        Returns
        -------
        str
            Lowercase SHA-256 hexadecimal digest.
        """
        return sha256_file(self.path(path))

    def remove(self, path: str) -> None:
        """Remove a replaceable local candidate before its canonical download.

        Raises
        ------
        ReleaseAssetError
            If the local candidate cannot be removed.

        Examples
        --------
        >>> from pathlib import Path
        >>> from tempfile import TemporaryDirectory
        >>> with TemporaryDirectory() as directory:
        ...     candidate = Path(directory) / "buildlimits-0.1.0.whl"
        ...     _ = candidate.write_bytes(b"stale candidate")
        ...     store = ArtefactStore(distribution_directory=Path(directory))
        ...     store.remove(candidate.name)
        ...     candidate.exists()
        False

        """
        try:
            self.path(path).unlink()
        except OSError as exc:
            message = f"Cannot remove local release candidate {path}: {exc}"
            raise ReleaseAssetError(message) from exc

    def bundles(self) -> list[str]:
        """List candidate evidence, e.g. one fresh build has one bundle.

        Returns
        -------
        list[str]
            Locally available Sigstore bundles.
        """
        return [path.name for path in self.evidence_directory.glob("*.sigstore.json")]
