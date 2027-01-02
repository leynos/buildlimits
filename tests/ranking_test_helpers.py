"""Compose the real ranking wiring over the existing recovery harness.

Only ranking observation tests share this setup. The helper creates no compiler
process and leaves cancellation and report faults explicit in each test.
"""

import dataclasses as dc
import typing as typ

from buildlimits.journal_success import Summaries
from buildlimits.metrics import Metrics
from buildlimits.supervisor_outcome_setup import build_shell

if typ.TYPE_CHECKING:
    from cache_recovery_harness import Harness, HarnessFactory
    from conftest import RecordingSink


def ranking_harness(factory: HarnessFactory, sink: RecordingSink) -> Harness:
    """Build a supervisor with real label wiring and a recorded metric sink.

    Parameters
    ----------
    factory : HarnessFactory
        Builds the harness and owns its cleanup.
    sink : RecordingSink
        Receives the supervisor's metric records.

    Returns
    -------
    Harness
        The owned test harness whose label source is ready to compose a request.
    """
    harness = factory.build()
    supervisor = harness.supervisor
    supervisor.metrics = Metrics(sink)
    # One record per observation, so a test can read each from the sink.
    supervisor.settings = dc.replace(
        supervisor.settings, journal_success_records="each"
    )
    supervisor.summaries = Summaries.from_setting("each")
    _, supervisor.groups.labels = build_shell(supervisor)
    return harness
