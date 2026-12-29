"""Check read-only recovery projections without host effects.

The tests cover ``recovery_outlook``, ``recovery_guidance`` and
``status_render``; patched journal and scripted state boundaries prove that
projection does not issue host operations or mutate the transaction.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import pytest

from buildlimits import (
    recovery_guidance,
    recovery_outlook,
    recovery_reporting,
    status_render,
    status_snapshot,
)
from buildlimits.admission_state import Counts
from buildlimits.recovery_policy import State
from buildlimits.recovery_starvation import (
    RECOVERY_STALE_DRAIN_SECONDS,
    StarvationReading,
)


def _reading(drain_age: float) -> StarvationReading:
    """Build a manual-policy reading whose stale hold needs a warning."""
    return StarvationReading(
        cache_mode="sccache",
        policy="manual",
        cooling=0.0,
        now=1.0,
        counts=Counts(1, 1, 0, 0, 1, 4, 0),
        fault_kind="live_work",
        zero_visible_roots=False,
        drain_age=drain_age,
    )


def test_stale_warning_decision_is_pure_and_returns_announcement_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller owns logging and retains the returned per-run state."""
    journal_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        recovery_reporting,
        "log",
        lambda *args, **kwargs: journal_calls.append((args, kwargs)),
    )

    reading = _reading(RECOVERY_STALE_DRAIN_SECONDS)
    first = recovery_guidance.warn_if_stale(reading, is_announced=False)
    repeated = recovery_guidance.warn_if_stale(reading, is_announced=first.is_announced)
    young = recovery_guidance.warn_if_stale(
        dc.replace(reading, drain_age=RECOVERY_STALE_DRAIN_SECONDS - 1.0),
        is_announced=True,
    )

    assert first.should_announce is True, "the first silent stale reading is due"
    assert first.is_announced is True, "the returned state marks this run"
    assert repeated.should_announce is False, "an announced run stays quiet"
    assert repeated.is_announced is True, "later stale readings retain the mark"
    assert young.should_announce is False, "a young run is not announced"
    assert young.is_announced is False, "a young reading clears the old run mark"
    assert not journal_calls, "the decision never writes the journal"


def test_recovery_fault_stays_raw_until_rendering_escapes_one_line() -> None:
    """Structured status keeps the fault; the human line escapes it once."""
    fault = "cache\n\x1b[31mfailed \u2603"
    snapshot = recovery_outlook.RecoverySnapshot(
        0.0,
        State(phase="stopping", last_fault=fault),
        recovery_outlook.Outlook(automatic=False, opens_in=None, pending=False),
    )

    document = status_snapshot.recovery_document(snapshot)
    assert document["last_fault"] == fault, "the structured projection stays raw"

    lines = status_render.render({"cache_recovery": document}).splitlines()
    expected = f"cache recovery last fault: {ascii(fault)[1:-1]}"
    fault_lines = [
        line for line in lines if line.startswith("cache recovery last fault:")
    ]
    assert fault_lines == [expected], "the renderer escapes controls exactly once"
