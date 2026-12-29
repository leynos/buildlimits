"""Translate recovery effects into bounded GitHub and PyPI invocations.

ReleaseAdapter implements ReleaseOperations for release_recovery. It receives
a command runner and owns client flags, file removal, digest reads and proof
verification. Source selection and reconciliation order belong to the recovery
policy. Discovery and draft creation are provided by release_queries.
"""

import dataclasses as dc
import json
import typing as typ

from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import download_pypi_file, require_success
from scripts.release_files import sha256_file
from scripts.release_provenance import has_matching_subject

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from scripts.release_assets import PypiFile
    from scripts.release_commands import Result
    from scripts.release_ports import ProvenancePolicy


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
    ...     adapter = ReleaseAdapter(lambda _: Result(0, "", ""))
    ...     len(adapter.digest(path))
    64
    """

    runner: cabc.Callable[[list[str]], Result]
    report: cabc.Callable[[str], None] = lambda _line: None

    def verify(self, path: Path, bundle: Path, identity: ProvenancePolicy) -> bool:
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
            str(path),
            "--bundle",
            str(bundle),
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
        return has_matching_subject(document, path.name, sha256_file(path))

    def download(self, tag: str, path: Path) -> None:
        """Fetch one immutable asset, e.g. download('v1', Path('file.whl'))."""
        require_success(
            self.runner([
                "gh",
                "release",
                "download",
                tag,
                "--pattern",
                path.name,
                "--output",
                str(path),
            ]),
            "gh release download",
        )

    def publish(self, tag: str, prerelease: str) -> None:
        """Publish the verified draft, e.g. publish("v1.0.0", "false").

        Client refusal propagates as a release error.
        """
        require_success(
            self.runner([
                "gh",
                "release",
                "edit",
                tag,
                "--draft=false",
                f"--prerelease={prerelease}",
            ]),
            "gh release edit",
        )

    def upload(self, tag: str, path: Path) -> None:
        """Upload a missing asset, e.g. upload('v1', Path('proof.json'))."""
        self.report(f"release upload={path.name}")
        require_success(
            self.runner(["gh", "release", "upload", tag, str(path)]),
            "upload release asset",
        )

    def restore_pypi(self, entry: PypiFile, path: Path) -> None:
        """Restore canonical bytes, e.g. replace a differing local wheel."""
        download_pypi_file(entry, path, runner=self.runner)

    @staticmethod
    def digest(path: Path) -> str:
        """Read file identity, e.g. digest(Path('wheel.whl')) hashes its bytes.

        Returns
        -------
        str
            Lowercase SHA-256 hexadecimal digest.
        """
        return sha256_file(path)

    @staticmethod
    def remove(path: Path) -> None:
        """Remove a replaceable local candidate before its canonical download.

        For example, a stale wheel is removed before restoring the verified
        PyPI bytes::

            from pathlib import Path
            from tempfile import TemporaryDirectory

            with TemporaryDirectory() as directory:
                candidate = Path(directory) / "buildlimits-0.1.0.whl"
                candidate.write_bytes(b"stale candidate")
                ReleaseAdapter.remove(candidate)
                assert not candidate.exists()

        Raises
        ------
        ReleaseAssetError
            If the local candidate cannot be removed.
        """
        try:
            path.unlink()
        except OSError as exc:
            message = f"Cannot remove local release candidate {path.name}: {exc}"
            raise ReleaseAssetError(message) from exc

    @staticmethod
    def bundles(directory: Path) -> list[Path]:
        """List candidate evidence, e.g. one fresh build has one bundle.

        Returns
        -------
        list[Path]
            Locally available Sigstore bundles.
        """
        return list(directory.glob("*.sigstore.json"))
