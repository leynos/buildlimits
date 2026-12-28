"""Validate detached adapter evidence before it reaches pure recovery policy."""

import pytest

from buildlimits.cache_accounting import accounting_fact
from buildlimits.recovery_policy import AccountingFact


@pytest.mark.parametrize("value", [False, True, None, "0", 0.0, [], {}])
def test_malformed_accounting_never_proves_empty(value: object) -> None:
    """False and numeric lookalikes must never authorize a restart."""
    assert accounting_fact(value) is AccountingFact.INVALID, "require an integer"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, AccountingFact.EMPTY),
        (1, AccountingFact.REMAINING),
        (-1, AccountingFact.REMAINING),
    ],
)
def test_integer_accounting_reports_evidence(
    value: int, expected: AccountingFact
) -> None:
    """Only exactly zero proves there is no remaining backend work."""
    assert accounting_fact(value) is expected, "translate the validated count"
