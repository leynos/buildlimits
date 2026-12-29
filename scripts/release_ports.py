"""Describe recovery operations and accepted provenance identity.

Purpose-shaped ports separate GitHub, PyPI, local persistence and provenance.
RecoveryPorts holds their independent implementations for orchestration.
ProvenancePolicy carries the source and signer identity
from CLI composition to verification without reading workflow environment.
"""

import dataclasses as dc
import enum
import typing as typ

if typ.TYPE_CHECKING:
    from scripts.release_assets import PypiFile


class DraftState(enum.Enum):
    """Typed lookup presence, e.g. ABSENT permits draft creation."""

    FOUND = "found"
    ABSENT = "absent"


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


class DraftOperations(typ.Protocol):
    """Draft presence and creation, e.g. absence permits one serialized write."""

    def draft_exists(self, tag: str, /) -> DraftState:
        """Read presence, e.g. an authenticated empty inventory is ABSENT."""
        ...

    def create_draft(self, tag: str, /) -> None:
        """Create a private draft, e.g. create_draft("v3") verifies the tag."""
        ...


class GitHubReleaseOperations(DraftOperations, typ.Protocol):
    """GitHub release transport, e.g. download an immutable named wheel."""

    def download(self, tag: str, name: str, /) -> None:
        """Fetch one asset, e.g. download("v3", "wheel.whl") writes its bytes."""
        ...

    def upload(self, tag: str, name: str, /) -> None:
        """Upload an absent asset, e.g. upload("v3", "proof.sigstore.json")."""
        ...

    def publish(self, tag: str, *, prerelease: bool) -> None:
        """Un-draft a verified release, e.g. publish("v3", prerelease=False)."""
        ...


class ArtefactStoreOperations(typ.Protocol):
    """Local artefact persistence, e.g. read a named archive's byte identity."""

    def digest(self, name: str, /) -> str:
        """Read SHA-256, e.g. digest("wheel.whl") returns 64 hex characters."""
        ...

    def remove(self, name: str, /) -> None:
        """Remove replaceable bytes, e.g. remove("wheel.whl") unlinks one file."""
        ...

    def bundles(self) -> list[str]:
        """List local evidence, e.g. one build returns ["1-1.sigstore.json"]."""
        ...


class PypiRestorationOperations(typ.Protocol):
    """Canonical PyPI bytes, e.g. replace a candidate with its published copy."""

    def restore_pypi(self, entry: PypiFile, name: str, /) -> None:
        """Restore exact bytes, e.g. a differing wheel is downloaded afresh."""
        ...


class ProvenanceVerificationOperations(typ.Protocol):
    """Accepted source identity, e.g. altered bytes cannot verify."""

    def verify(self, name: str, bundle: str, identity: ProvenancePolicy, /) -> bool:
        """Verify exact subject, e.g. an unrelated file returns False."""
        ...


@dc.dataclass(frozen=True, slots=True)
class RecoveryPorts:
    """Compose independent recovery boundaries without merging their APIs.

    Each component can be replaced independently. For example, an in-memory
    store double can accompany a real verifier without implementing transport.
    """

    github: GitHubReleaseOperations
    pypi: PypiRestorationOperations
    store: ArtefactStoreOperations
    verifier: ProvenanceVerificationOperations
