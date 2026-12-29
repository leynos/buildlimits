"""Describe recovery operations and accepted provenance identity.

ReleaseOperations is implemented by release_gateway.ReleaseAdapter and injected
into release_recovery. ProvenancePolicy carries the source and signer identity
from CLI composition to verification without reading workflow environment.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from scripts.release_assets import PypiFile


@dc.dataclass(frozen=True, slots=True)
class ProvenancePolicy:
    """The signer and source identity permitted by this release invocation.

    Examples
    --------
    >>> identity = ProvenancePolicy(
    ...     "owner/project", "refs/tags/v1.0.0", "abc",
    ...     "owner/project/.github/workflows/release.yml",
    ...     "https://slsa.dev/provenance/v1",
    ... )
    >>> identity.ref
    'refs/tags/v1.0.0'
    """

    repository: str
    ref: str
    sha: str
    signer_workflow: str
    predicate_type: str


class ReleaseOperations(typ.Protocol):
    """Named host effects whose ordering is selected by recovery policy.

    Examples
    --------
    A recovery adapter implements the named operations. For example, an
    altered local archive is removed and fetched only after its advertised
    digest is available.
    """

    def verify(self, name: str, bundle: str, identity: ProvenancePolicy, /) -> bool:
        """Verify source and exact subject, e.g. altered bytes return False."""
        ...

    def download(self, tag: str, name: str, /) -> None:
        """Fetch one immutable asset, e.g. download('v1', 'file.whl')."""
        ...

    def upload(self, tag: str, name: str, /) -> None:
        """Upload a missing asset, e.g. upload('v1', 'proof.json')."""
        ...

    def restore_pypi(self, entry: PypiFile, name: str, /) -> None:
        """Restore canonical bytes, e.g. replace a differing local wheel."""
        ...

    def digest(self, name: str, /) -> str:
        """Read file identity, e.g. digest('wheel.whl') hashes its bytes."""
        ...

    def remove(self, name: str, /) -> None:
        """Remove a replaceable local candidate before its canonical download."""
        ...

    def bundles(self) -> list[str]:
        """List candidate evidence, e.g. one fresh build has one bundle."""
        ...
