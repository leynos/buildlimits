"""Report and wait between release discovery attempts.

Index visibility and draft creation share this timing effect. Their callers
retain the retry budgets and decisions, while this helper emits the same two
diagnostic lines and invokes the supplied sleep operation once.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from scripts.release_draft import DraftPolicy
    from scripts.release_index import IndexPolicy


def pause_retry(message: str, attempt: int, policy: DraftPolicy | IndexPolicy) -> None:
    """Pause between attempts, e.g. attempt 0 of three reports retry 1/3."""
    if attempt + 1 < policy.attempts:
        policy.report(f"{message}; retry {attempt + 1}/{policy.attempts}")
        policy.report(f"Retry delay: {policy.delay}s")
        policy.sleep(policy.delay)
