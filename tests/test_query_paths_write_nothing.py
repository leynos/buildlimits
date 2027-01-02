"""Asking about the supervisor or its journal changes and writes nothing."""

import dataclasses as dc
import json
import typing as typ

from conftest import RecordingSink

from buildlimits import status
from buildlimits.config import SupervisorConfig
from buildlimits.metrics import Metrics
from buildlimits.metrics_query import Window
from buildlimits.metrics_records import SUPERVISOR_UNIT, _decode
from buildlimits.metrics_report import report
from buildlimits.summary_totals import RankEvent
from buildlimits.supervisor import Supervisor, SupervisorTelemetry

if typ.TYPE_CHECKING:
    import pytest


def test_describing_the_supervisor_writes_nothing_and_keeps_the_totals(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A status read leaves what summary mode has counted for ``gauges``."""
    sink = RecordingSink()
    supervisor = Supervisor(
        SupervisorConfig(cache_mode="sccache"),
        clock=lambda: 100.0,
        telemetry=SupervisorTelemetry(metrics=Metrics(sink)),
    )
    totals = supervisor.summaries.totals
    totals.note_placement(0.5)
    totals.note_rank(RankEvent.SHIM_RANK_FALLBACK, 3)
    counted = dc.asdict(totals)

    with supervisor.selector:
        first, second = status.describe(supervisor), status.describe(supervisor)

    assert first == second, "asking twice gives one answer"
    assert dc.asdict(totals) == counted, "nothing was settled or counted"
    assert not sink.records, "no record was written"
    assert capsys.readouterr() == ("", ""), "no line was written"


def test_reporting_on_a_window_writes_nothing_and_leaves_its_records(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every section is read from the records, which stay as they were."""
    base = {
        "BUILD_LIMITS_SCHEMA": "1",
        "BUILD_LIMITS_SOURCE": "supervisor",
        "_SYSTEMD_USER_UNIT": SUPERVISOR_UNIT,
        # The journal stamps every record; the ranking totals are read in order.
        "__REALTIME_TIMESTAMP": "1798761600000000",
    }
    records = _decode(
        [
            json.dumps(base | fields)
            for fields in (
                {
                    "BUILD_LIMITS_EVENT": "outcome_store",
                    "BUILD_LIMITS_STORE_OPERATION": "append",
                    "BUILD_LIMITS_STORE_REASON": "none",
                    "BUILD_LIMITS_STORE_RECORDS": "2",
                    "BUILD_LIMITS_STORE_EVENTS": "2",
                    "BUILD_LIMITS_RECORD_SHAPE": "3",
                },
                {
                    "BUILD_LIMITS_EVENT": "gauges",
                    "BUILD_LIMITS_SHIM_RANK_FALLBACKS": "3",
                },
            )
        ],
        "all",
    )
    before = [dict(record.fields) for record in records]
    window = Window(records, 3600, False)

    first, second = report(window), report(window)

    assert first == second, "the report depends only on its window"
    assert {"ranking", "summary_window_note", "newer_shape_records"} <= set(first), (
        "the sections this window holds were all built"
    )
    assert [dict(record.fields) for record in records] == before, "records unchanged"
    out, err = capsys.readouterr()
    assert not out + err, "reporting prints nothing itself"
