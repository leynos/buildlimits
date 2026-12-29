"""Create drafts explicitly after bounded read-only presence queries.

The CLI supplies the retry budget, timing and output. Queries return typed
presence. Its injected draft writer creates only after repeated absent results.
"""

import dataclasses as dc
import typing as typ

from scripts.release_ports import DraftState
from scripts.release_retry import pause_retry

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_ports import DraftOperations


@dc.dataclass(frozen=True, slots=True)
class DraftPolicy:
    """Bound retries, e.g. DraftPolicy(3, 2, sleep, report) retries twice."""

    attempts: int
    delay: float
    sleep: cabc.Callable[[float], None]
    report: cabc.Callable[[str], None]


def create_draft_if_absent(
    tag: str, adapter: DraftOperations, policy: DraftPolicy
) -> None:
    """Create on absence, e.g. an existing v1.0.0 causes no mutation.

    The check-then-create sequence relies on the release workflow's
    release-${{ github.ref }} concurrency group to serialize same-tag writers.
    """
    for attempt in range(policy.attempts):
        if adapter.draft_exists(tag) is DraftState.FOUND:
            policy.report(f"Reusing the existing release for {tag}.")
            return
        pause_retry("GitHub draft not found", attempt, policy)
    adapter.create_draft(tag)
    policy.report(f"Created a draft release for {tag}.")
