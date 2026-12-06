"""Properties of the drain root proofs and the fault detail boundary."""

import itertools
import typing as typ

import pytest
from drain_fault_helpers import Journal, blank, record, record_twice
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import drain_faults, drain_status, server_drain
from buildlimits.cache_backend import LiveCacheWorkError, StoppedPopulatedCacheError
from buildlimits.drain_guidance import FAULT_PREFIXES, FaultKind, classify
from buildlimits.sccache import SccacheError

if typ.TYPE_CHECKING:
    from buildlimits.cache_backend import CacheError

_KINDS = st.sampled_from([None, *typ.get_args(FaultKind.__value__)])
_ROOTS = st.one_of(st.none(), st.integers(min_value=0, max_value=10_000))
_ERROR_KINDS = st.sampled_from([
    "manager",
    "stopped",
    "live_zero",
    "live_positive",
    "live_unknown",
])


@st.composite
def _errors(draw: st.DrawFn) -> CacheError:
    """Generate one probe failure of a varied kind and detail."""
    kind = draw(_ERROR_KINDS)
    detail = draw(st.text(max_size=80))
    if kind == "manager":
        return SccacheError(detail)
    if kind == "stopped":
        return StoppedPopulatedCacheError(detail)
    roots = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=100)))
    return LiveCacheWorkError(detail, roots=roots)


@given(kind=_KINDS, roots=_ROOTS)
def test_root_proofs_are_exclusive_and_require_live_work(
    kind: str | None, roots: int | None
) -> None:
    """Neither root proof can be true for a manager fault or an unknown count."""
    state = server_drain.DrainState(
        kind=typ.cast("FaultKind | None", kind),
        fault_roots=roots,
    )
    zero = drain_status.zero_visible_roots(state)
    visible = drain_status.roots_are_visible(state)

    assert not (zero and visible), "the two root proofs are exclusive"
    assert zero == (kind == "live_work" and roots == 0), (
        "zero roots are proved only by live work and an established zero"
    )
    assert visible == (kind == "live_work" and roots is not None and roots > 0), (
        "visible roots are proved only by live work and a positive count"
    )
    if roots is None:
        assert not zero, "an unknown count is not the zero proof"
        assert not visible, "an unknown count is not a visible root"


@given(detail=st.text(max_size=1000))
def test_a_fault_detail_is_truncated_before_storage_and_journal(
    detail: str,
) -> None:
    """Both the state and the journal keep the same escaped 400-character detail."""
    expected = ascii(detail[:400])[1:-1]
    journal = Journal()

    state = record(SccacheError(detail), journal)

    assert state.fault == expected, "the stored detail is truncated and escaped"
    assert journal.lines == [f"{FAULT_PREFIXES['manager']}{expected}"], (
        "the journal uses the same detail"
    )


@given(detail=st.text(max_size=1000))
def test_repeating_a_fault_never_repeats_the_journal_line(detail: str) -> None:
    """A repeated identical fault spends attempts without another write."""
    state, journal = record_twice(SccacheError(detail))

    assert state.attempts == 2, "each observation spends an attempt"
    assert journal.writes == 1, "unchanged wording is written once"


@given(errors=st.lists(_errors(), max_size=20))
def test_a_sequence_of_faults_preserves_the_accounting_invariants(
    errors: list[CacheError],
) -> None:
    """Attempts, root proofs, retry budget and journal dedup hold for any sequence."""
    state, journal, ports = blank()
    for error in errors:
        drain_faults.record_fault(state, error, ports)

    assert state.attempts == len(errors), "each call spends one attempt"
    if not errors:
        assert not journal.lines, "an empty sequence writes nothing"
        return
    last = errors[-1]
    assert state.kind == classify(last), "the last fault kind is current"
    expected_roots = last.roots if isinstance(last, LiveCacheWorkError) else None
    assert state.fault_roots == expected_roots, "the last root proof is current"
    if len(errors) >= drain_faults.DRAIN_FAILURE_LIMIT:
        assert state.next_poll == drain_faults.DRAIN_RETRY_SECONDS, (
            "the retry deadline is set once the budget is spent"
        )
    else:
        assert state.next_poll == pytest.approx(0.0), "the retry deadline stays clear"

    fault_prefixes = tuple(FAULT_PREFIXES.values())
    fault_lines = [line for line in journal.lines if line.startswith(fault_prefixes)]
    assert all(a != b for a, b in itertools.pairwise(fault_lines)), (
        "unchanged fault wording is never repeated consecutively"
    )
    guidance = [line for line in journal.lines if not line.startswith(fault_prefixes)]
    assert all(a != b for a, b in itertools.pairwise(guidance)), (
        "unchanged recovery guidance is never repeated consecutively"
    )
