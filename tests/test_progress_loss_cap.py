"""Generated delivery histories saturate fixed loss accounting consistently."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import progress_loss
from buildlimits.progress_loss import LossCause, LossLedger


@given(
    cap=st.integers(min_value=1, max_value=100),
    causes=st.lists(st.sampled_from(list(LossCause)), max_size=200),
)
def test_loss_counter_cap_preserves_category_order(
    cap: int, causes: list[LossCause]
) -> None:
    """Every prefix respects the ceiling with declaration order breaking ties."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(progress_loss, "MAX_COUNTER", cap)
        ledger = LossLedger()
        counts = dict.fromkeys(LossCause, 0)
        for total, cause in enumerate(causes, start=1):
            ledger.record(cause)
            counts[cause] = min(cap, counts[cause] + 1)
            assert ledger.summary.dropped == min(cap, total), "total saturates"
            assert ledger.snapshot() == counts, "each fixed category saturates"
            expected = max(LossCause, key=counts.__getitem__)
            assert ledger.summary.dominant_cause is expected, "stable tie order"
