"""Translate a detached cache's accounting response into policy evidence.

The recovery driver uses this boundary after invoking the selected adapter.
Only an integer zero proves emptiness; malformed values never authorize restart.
"""

from buildlimits.recovery_policy import AccountingFact


def accounting_fact(remaining: object) -> AccountingFact:
    """Validate an adapter response, e.g. False supplies invalid evidence.

    Returns
    -------
    AccountingFact
        Proven emptiness, remaining work or invalid adapter evidence.
    """
    if isinstance(remaining, bool) or not isinstance(remaining, int):
        return AccountingFact.INVALID
    return AccountingFact.REMAINING if remaining else AccountingFact.EMPTY
