"""Generate descriptor boundaries and bounded activation retry schedules.

These properties exercise input ranges through the host boundary and ensure
that success ends retries without consuming the remaining schedule.
"""

import resource
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import bus_properties, setup_activation, setup_host, setup_limits
from buildlimits.setup_contract import MIN_NOFILE, SetupError


@given(hard=st.one_of(st.integers(min_value=0), st.just(resource.RLIM_INFINITY)))
def test_descriptor_ceiling_matches_manager_validation(hard: int) -> None:
    """Finite ceilings obey the minimum and the unlimited sentinel permits it."""
    accepted = hard == resource.RLIM_INFINITY or hard >= MIN_NOFILE
    assert setup_limits.supports_descriptors(hard, MIN_NOFILE) == accepted, (
        "descriptor support follows the kernel ceiling"
    )
    with mock.patch.object(setup_host, "check_units") as check:
        if accepted:
            setup_host.inspect_manager(Path("units"), (hard, []), Path("assets"))
            check.assert_called_once()
        else:
            with pytest.raises(SetupError, match="LimitNOFILE"):
                setup_host.inspect_manager(Path("units"), (hard, []), Path("assets"))
            check.assert_not_called()


@given(
    delays=st.lists(st.floats(min_value=0, max_value=10, allow_nan=False), max_size=8),
    success=st.integers(min_value=0, max_value=10),
)
def test_retry_schedule_stops_at_first_success(
    delays: list[float], success: int
) -> None:
    """Only transport failures consume a delay and success prevents later calls."""
    identity = (123, ["/units"])
    failures = min(success, len(delays) + 1)
    attempt = mock.Mock(
        side_effect=[
            *[bus_properties.BusCallError("cold") for _ in range(failures)],
            identity,
        ]
    )
    sleep = mock.Mock()
    if success > len(delays):
        with pytest.raises(bus_properties.BusCallError, match="attempts"):
            setup_activation.retry_activation(attempt, delays, sleep)
    else:
        assert setup_activation.retry_activation(attempt, delays, sleep) == identity, (
            "return the first successful identity"
        )
    assert attempt.call_count == min(success + 1, len(delays) + 1), (
        "attempt only through success or schedule exhaustion"
    )
    assert sleep.call_args_list == [mock.call(delay) for delay in delays[:failures]], (
        "wait after each failed nonfinal attempt in schedule order"
    )


def test_pure_ceiling_validation_never_reads_units() -> None:
    """The numeric ceiling rule needs no filesystem ownership observation."""
    with mock.patch.object(
        setup_host, "check_units", side_effect=AssertionError("unexpected inspection")
    ):
        setup_host.validate_ceiling(MIN_NOFILE)
        with pytest.raises(SetupError, match="LimitNOFILE"):
            setup_host.validate_ceiling(MIN_NOFILE - 1)
