"""Translate recovery effects into bounded GitHub and PyPI invocations.

ReleaseAdapter implements ReleaseOperations for release_recovery. It receives
a command runner and owns client flags, file removal, digest reads and proof
verification. Source selection and reconciliation order belong to the recovery
policy. Discovery and draft creation are composed by release_draft.
"""

import dataclasses as dc
import json
import typing as typ
from pathlib import Path

from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import download_pypi_file, require_success
from scripts.release_files import sha256_file
from scripts.release_provenance import has_matching_subject
from scripts.release_queries import lookup_draft

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_assets import PypiFile
    from scripts.release_commands import Result
    from scripts.release_ports import DraftState, ProvenancePolicy


@dc.dataclass(frozen=True, slots=True)
class ReleaseAdapter:
    """Named release effects backed by one injected command runner.

    Examples
    --------
    >>> from pathlib import Path
    >>> from tempfile import TemporaryDirectory
    >>> from scripts.release_commands import Result
    >>> with TemporaryDirectory() as directory:
    ...     path = Path(directory) / "proof.json"
    ...     _ = path.write_text("{}", encoding="utf-8")
    ...     adapter = ReleaseAdapter(
    ...         lambda _: Result(0, "", ""), distribution_directory=Path(directory)
    ...     )
    ...     len(adapter.digest(path.name))
    64
    """

    runner: cabc.Callable[[list[str]], Result]
    report: cabc.Callable[[str], None] = lambda _line: None
    distribution_directory: Path = Path()
    evidence_directory: Path = Path()
    repository: str = ""

    def _path(self, name: str) -> Path:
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

    def verify(self, path: str, bundle: str, identity: ProvenancePolicy) -> bool:
        """Verify source and exact subject, e.g. altered bytes return False.

        Returns
        -------
        bool
            Whether verified provenance contains this exact distribution.

        Raises
        ------
        ReleaseAssetError
            If the verifier returns invalid JSON.
        """
        repo = identity.repository
        result = self.runner([
            "gh",
            "attestation",
            "verify",
            str(self._path(path)),
            "--bundle",
            str(self._path(bundle)),
            "--repo",
            repo,
            "--signer-workflow",
            identity.signer_workflow,
            "--source-ref",
            identity.ref,
            "--source-digest",
            identity.sha,
            "--predicate-type",
            identity.predicate_type,
            "--deny-self-hosted-runners",
            "--format",
            "json",
        ])
        require_success(result, "gh attestation verify")
        try:
            document = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            msg = "invalid verifier JSON"
            raise ReleaseAssetError(msg) from error
        return has_matching_subject(document, path, sha256_file(self._path(path)))

    def download(self, tag: str, path: str) -> None:
        """Fetch one immutable asset, e.g. download('v1', 'file.whl')."""
        require_success(
            self.runner([
                "gh",
                "release",
                "download",
                tag,
                "--pattern",
                path,
                "--output",
                str(self._path(path)),
            ]),
            "gh release download",
        )

    def draft_exists(self, tag: str) -> DraftState:
        """Read presence, e.g. an invisible repository raises an error.

        Returns
        -------
        DraftState
            Presence from the explicitly bound repository inventory.
        """
        return lookup_draft(tag, self.repository, self.runner)

    def create_draft(self, tag: str) -> None:
        """Create a private draft, e.g. create_draft("v1.0.0") verifies its tag."""
        require_success(
            self.runner([
                "gh",
                "release",
                "create",
                tag,
                "--draft",
                "--verify-tag",
                "--generate-notes",
                "--title",
                tag,
                "--repo",
                self.repository,
            ]),
            "gh release create",
        )

    def publish(self, tag: str, *, prerelease: bool) -> None:
        """Publish the verified draft, e.g. publish("v1.0.0", prerelease=False).

        Client refusal propagates as a release error.
        """
        require_success(
            self.runner([
                "gh",
                "release",
                "edit",
                tag,
                "--draft=false",
                f"--prerelease={str(prerelease).lower()}",
            ]),
            "gh release edit",
        )

    def upload(self, tag: str, path: str) -> None:
        """Upload a missing asset, e.g. upload('v1', 'proof.json')."""
        self.report(f"release upload={path}")
        require_success(
            self.runner(["gh", "release", "upload", tag, str(self._path(path))]),
            "upload release asset",
        )

    def restore_pypi(self, entry: PypiFile, path: str) -> None:
        """Restore canonical bytes, e.g. replace a differing local wheel."""
        download_pypi_file(entry, self._path(path), runner=self.runner)

    def digest(self, path: str) -> str:
        """Read file identity, e.g. digest('wheel.whl') hashes its bytes.

        Returns
        -------
        str
            Lowercase SHA-256 hexadecimal digest.
        """
        return sha256_file(self._path(path))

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
        >>> from scripts.release_commands import Result
        >>> with TemporaryDirectory() as directory:
        ...     candidate = Path(directory) / "buildlimits-0.1.0.whl"
        ...     _ = candidate.write_bytes(b"stale candidate")
        ...     adapter = ReleaseAdapter(
        ...         lambda _: Result(0, "", ""),
        ...         distribution_directory=Path(directory),
        ...     )
        ...     adapter.remove(candidate.name)
        ...     candidate.exists()
        False

        """
        try:
            self._path(path).unlink()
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
