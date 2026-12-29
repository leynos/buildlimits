"""Verify release provenance using the accepted signer and source identity.

ProvenanceVerifier owns attestation flags, result decoding and exact subject
matching. It asks ArtefactStore for paths and digests, leaving canonical byte
selection and recovery sequencing to the domain policy.
"""

import dataclasses as dc
import json
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result
    from scripts.release_store import ArtefactStore

from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import require_success
from scripts.release_provenance import has_matching_subject

if typ.TYPE_CHECKING:
    from scripts.release_ports import ProvenancePolicy


@dc.dataclass(frozen=True, slots=True)
class ProvenanceVerifier:
    """Exact-subject verification, e.g. an unrelated bundle returns False."""

    runner: cabc.Callable[[list[str]], Result]
    store: ArtefactStore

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
            str(self.store.path(path)),
            "--bundle",
            str(self.store.path(bundle)),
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
        return has_matching_subject(document, path, self.store.digest(path))
