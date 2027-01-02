"""Compose the real ranking wiring over the existing recovery harness.

Only ranking observation tests share this setup. The helper creates no compiler
process and leaves cancellation and report faults explicit in each test.
"""

import dataclasses as dc
import typing as typ

from buildlimits.journal import Journal
from buildlimits.journal_success import Summaries
from buildlimits.metrics import Metrics
from buildlimits.supervisor_composition import outcome_wiring

if typ.TYPE_CHECKING:
    from cache_recovery_harness import Harness, HarnessFactory
    from conftest import RecordingSink

    from buildlimits.supervisor import Supervisor
    from buildlimits.supervisor_outcome_setup import OutcomeWiring


def wired(supervisor: object) -> OutcomeWiring:
    """Compose the recorder shell and label source as ``Supervisor.start`` does.

    Parameters
    ----------
    supervisor : object
        A supervisor, or the stand-in parts of one that composition reads.

    Returns
    -------
    OutcomeWiring
        The shell and its unstarted label source.
    """
    wiring, _setup = outcome_wiring(typ.cast("Supervisor", supervisor), Journal())
    return wiring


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
    (_, supervisor.groups.labels), _setup = outcome_wiring(supervisor, Journal())
    return harness
