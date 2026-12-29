"""Translate GitHub release operations into bounded client invocations.

GitHubReleaseClient owns draft reads and writes, immutable asset transport
and publication. Local path resolution is delegated to ArtefactStore.
Provenance verification and PyPI restoration have independent adapters.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result
    from scripts.release_ports import DraftState
    from scripts.release_store import ArtefactStore

from scripts.release_commands import require_success
from scripts.release_queries import lookup_draft


@dc.dataclass(frozen=True, slots=True)
class GitHubReleaseClient:
    """GitHub transport, e.g. create_draft("v3") creates one private release."""

    runner: cabc.Callable[[list[str]], Result]
    store: ArtefactStore
    repository: str
    report: cabc.Callable[[str], None] = lambda _line: None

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
                str(self.store.path(path)),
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
            self.runner(["gh", "release", "upload", tag, str(self.store.path(path))]),
            "upload release asset",
        )
