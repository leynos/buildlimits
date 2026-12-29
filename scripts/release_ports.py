"""Operations and source identity required by release recovery policy."""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from scripts.release_assets import PypiFile


@dc.dataclass(frozen=True, slots=True)
class ProvenancePolicy:
    """The signer and source identity permitted by this release invocation."""

    repository: str
    ref: str
    sha: str
    signer_workflow: str
    predicate_type: str


class ReleaseOperations(typ.Protocol):
    """Named host effects whose ordering is selected by recovery policy."""

    def verify(self, path: Path, bundle: Path, identity: ProvenancePolicy, /) -> bool:
        """Verify source and exact subject, e.g. altered bytes return False."""
        ...

    def download(self, tag: str, path: Path, /) -> None:
        """Fetch one immutable asset, e.g. download('v1', Path('file.whl'))."""
        ...

    def upload(self, tag: str, path: Path, /) -> None:
        """Upload a missing asset, e.g. upload('v1', Path('proof.json'))."""
        ...

    def restore_pypi(self, entry: PypiFile, path: Path, /) -> None:
        """Restore canonical bytes, e.g. replace a differing local wheel."""
        ...

    def digest(self, path: Path, /) -> str:
        """Read file identity, e.g. digest(Path('wheel.whl')) hashes its bytes."""
        ...

    def remove(self, path: Path, /) -> None:
        """Remove a replaceable local candidate before its canonical download."""
        ...

    def bundles(self, directory: Path, /) -> list[Path]:
        """List candidate evidence, e.g. one fresh build has one bundle."""
        ...
