"""Generated retention transitions settle the history the model expects.

The lifecycle suite drives the archive operation through generated histories.
This suite drives the retention-only operation over the same generated stores
and compares the rows, gaps and floor with the independent model, so the two
operations cannot disagree about what a bound means.
"""

import datetime as dt
import json
import os
import typing as typ

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from outcome_archive_helpers import NOW, policy, retain
from test_outcome_archive_lifecycle_properties import _HISTORY, _NO_EXPIRY_DAYS, _build

from buildlimits.outcome_history import read_history

if typ.TYPE_CHECKING:
    from pathlib import Path

    from test_outcome_archive_lifecycle_properties import _Store

    from buildlimits.outcome_archive import RunReport


_CAP = st.sampled_from([3, 4])
_DAYS = st.sampled_from([1, 10, 45])
_SETTINGS = settings(
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _persisted_floor(root: Path) -> int:
    """Return the floor the retention record holds.

    Returns
    -------
    int
        The recorded floor sequence.
    """
    from outcome_archive_helpers import layout

    document = json.loads(layout(root).retention_file.read_text(encoding="utf-8"))
    return document["floor_sequence"]


def _assert_modelled(state: _Store, root: Path, report: RunReport) -> None:
    """Assert replay, gaps and the floor against the independent model."""
    assert report.status == "ok", "every generated retention settles"
    assert read_history(state.layout).records == tuple(state.model.records), (
        "retention keeps exactly the rows the model keeps"
    )
    assert report.gaps == state.model.gaps, "the gaps match the model"
    assert _persisted_floor(root) == state.model.floor, (
        "the floor matches the model's contiguous deletion walk"
    )


def _generated(tmp_path: Path, history: tuple[int, int, int | None]) -> _Store:
    """Build one generated store under its own directory.

    Returns
    -------
    _Store
        The store and the model it should settle to.
    """
    older, recent, choice = history
    return _build(tmp_path / os.urandom(4).hex(), older, recent, choice)


# The generated lifecycle drives the real writer and retention passes through
# many store operations, so the global 30-second pytest timeout is too tight
# when the suite runs under xdist on a loaded host.
@given(history=_HISTORY, cap=_CAP)
@_SETTINGS
@pytest.mark.timeout(120)
def test_a_generated_record_cap_settles_the_modelled_history(
    tmp_path: Path, history: tuple[int, int, int | None], cap: int
) -> None:
    """The retention-only operation meets a record cap exactly as modelled."""
    state = _generated(tmp_path, history)

    root = state.root
    report = retain(root, policy(max_age_days=_NO_EXPIRY_DAYS, max_records=cap))
    state.model.record_run(state.model.trim(cap))

    _assert_modelled(state, root, report)


@given(history=_HISTORY, days=_DAYS)
@_SETTINGS
@pytest.mark.timeout(120)
def test_a_generated_age_cutoff_settles_the_modelled_history(
    tmp_path: Path, history: tuple[int, int, int | None], days: int
) -> None:
    """The retention-only operation applies an age cutoff as modelled."""
    state = _generated(tmp_path, history)

    root = state.root
    report = retain(root, policy(max_age_days=days))
    state.model.record_run(state.model.expire(NOW - dt.timedelta(days=days)))

    _assert_modelled(state, root, report)
