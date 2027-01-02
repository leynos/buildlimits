"""The ranking figure never overstates, and is exact when restarts show."""

import datetime as dt
import itertools

from hypothesis import example, given
from hypothesis import strategies as st

from buildlimits.metrics_rank_report import ranking_section
from buildlimits.metrics_records import Record

_START = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)


def _rising(steps: tuple[int, list[int]]) -> list[int]:
    """Turn a first total and its increments into one supervisor's readings."""
    first, increments = steps
    return list(itertools.accumulate(increments, initial=first))


_SUPERVISOR = st.tuples(st.integers(1, 6), st.lists(st.integers(0, 4), max_size=4)).map(
    _rising
)


@given(st.lists(_SUPERVISOR, min_size=1, max_size=4))
@example([[4, 5], [2]])
@example([[2], [3, 4]])
def test_the_figure_is_a_lower_bound_and_exact_when_restarts_show(
    supervisors: list[list[int]],
) -> None:
    """Each supervisor's last total is what it saw; their sum is the truth."""
    records = tuple(
        Record(
            "supervisor",
            "gauges",
            {"shim_rank_fallbacks": str(total)},
            _START + dt.timedelta(seconds=index),
        )
        for index, total in enumerate(itertools.chain.from_iterable(supervisors))
    )
    truth = sum(readings[-1] for readings in supervisors)

    section = ranking_section(records)

    figure = section["ranking"]
    assert isinstance(figure, dict), "a counted window has a section"
    counted = figure["shim_rank_fallbacks"]
    assert counted <= truth, "never more than the supervisors saw"
    if all(new[0] < old[-1] for old, new in itertools.pairwise(supervisors)):
        assert counted == truth, "every visible restart is added"
    assert ranking_section(records[::-1]) == section, "timestamps give the order"


def test_a_record_without_a_time_does_not_disturb_the_timed_totals() -> None:
    """Sorting an untimed record first once counted an earlier total again."""
    records = tuple(
        Record(
            "supervisor",
            "gauges",
            {"shim_rank_fallbacks": str(total)},
            None if total == 2 else _START + dt.timedelta(seconds=total),
        )
        for total in (1, 2, 3)
    )

    assert ranking_section(records) == {"ranking": {"shim_rank_fallbacks": 3}}, (
        "one supervisor counted three, not five"
    )
