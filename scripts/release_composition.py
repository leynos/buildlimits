"""Compose independent release effect boundaries from explicit inputs.

The CLI supplies the runner, directories and diagnostic sink. Tests can use
the same construction with an isolated runner, or replace each narrow port.
No process environment is read while composing these adapters.
"""

import typing as typ

from scripts.release_gateway import GitHubReleaseClient
from scripts.release_ports import RecoveryPorts
from scripts.release_restorer import PypiRestorer
from scripts.release_verifier import ProvenanceVerifier

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result
    from scripts.release_store import ArtefactStore


def recovery_ports(
    runner: cabc.Callable[..., Result],
    store: ArtefactStore,
    repository: str = "",
    report: cabc.Callable[[str], None] = lambda _: None,
) -> RecoveryPorts:
    """Compose recovery effects, e.g. a fake runner isolates every client.

    Returns
    -------
    RecoveryPorts
        Four independently replaceable recovery boundaries.
    """
    return RecoveryPorts(
        GitHubReleaseClient(runner, store, repository, report),
        PypiRestorer(runner, store),
        store,
        ProvenanceVerifier(runner, store),
    )
