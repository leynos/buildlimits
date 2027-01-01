"""Generate canonical RFC 0004 descriptor offers and reject invalid budgets.

Properties compare lease_offer.parse_descriptor_offer with generated decimal
rights, duplicate entries and malformed syntax. MAX_LOCKS bounds the offered
hold-only lock count while descriptor bounds remain shared with lease_fds.
The parser tests require no open kernel descriptors.
"""

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits.lease_fds import FIRST_LEASE_DESCRIPTOR, LAST_DESCRIPTOR
from buildlimits.lease_offer import MAX_LOCKS, parse_descriptor_offer

_DESCRIPTOR = st.integers(min_value=FIRST_LEASE_DESCRIPTOR, max_value=LAST_DESCRIPTOR)


@given(st.lists(_DESCRIPTOR, min_size=1, max_size=MAX_LOCKS + 1, unique=True))
@example(list(range(FIRST_LEASE_DESCRIPTOR, FIRST_LEASE_DESCRIPTOR + MAX_LOCKS)))
@example(list(range(FIRST_LEASE_DESCRIPTOR, FIRST_LEASE_DESCRIPTOR + MAX_LOCKS + 1)))
def test_offer_preserves_order_only_within_the_lock_budget(
    descriptors: list[int],
) -> None:
    """Cross the exact budget boundary without changing any descriptor syntax."""
    offer = "v1:" + ",".join(map(str, descriptors))
    if len(descriptors) > MAX_LOCKS:
        with pytest.raises(ValueError, match=r"^$"):
            parse_descriptor_offer(offer)
    else:
        assert parse_descriptor_offer(offer) == tuple(descriptors), (
            "canonical descriptor order is part of the producer handoff"
        )


@given(st.lists(_DESCRIPTOR, min_size=1, max_size=MAX_LOCKS, unique=True))
def test_offer_rejects_generated_leading_zero_aliases(
    descriptors: list[int],
) -> None:
    """A descriptor has one spelling, even when its number is otherwise valid."""
    entries = [str(number) for number in descriptors]
    entries[0] = "0" + entries[0]
    offer = "v1:" + ",".join(entries)

    with pytest.raises(ValueError, match=r"^$"):
        parse_descriptor_offer(offer)


def test_rfc_lock_limit_is_sixteen() -> None:
    """The RFC limit stays fixed at sixteen even if implementation constants drift."""
    accepted = tuple(range(FIRST_LEASE_DESCRIPTOR, FIRST_LEASE_DESCRIPTOR + 16))
    rejected = tuple(range(FIRST_LEASE_DESCRIPTOR, FIRST_LEASE_DESCRIPTOR + 17))

    assert parse_descriptor_offer("v1:" + ",".join(map(str, accepted))) == accepted, (
        "sixteen lease descriptors remain the accepted boundary"
    )
    with pytest.raises(ValueError, match=r"^$"):
        parse_descriptor_offer("v1:" + ",".join(map(str, rejected)))
