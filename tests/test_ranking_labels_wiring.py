"""The supervisor routes sccache compiles through a ranking shim in every mode."""

import io
import typing as typ
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from concrete_rustc import concrete_rustc
from ranking_test_helpers import wired

from buildlimits import supervisor_outcomes
from buildlimits.admission_state import snapshot
from buildlimits.compiler_shim import MARKER_VARIABLE, OOM_REPORT_VARIABLE, OOM_VARIABLE
from buildlimits.config import SupervisorConfig
from buildlimits.journal import Journal
from buildlimits.journal_priority import Priority
from buildlimits.journal_stream import line_prefix
from buildlimits.journal_success import Summaries
from buildlimits.oom_rank import warning_ranker
from buildlimits.request_labels import NO_LABELS
from buildlimits.supervisor_composition import outcome_wiring
from buildlimits.supervisor_label_setup import LabelSetup, recording_labels
from buildlimits.supervisor_outcome_setup import start_labels

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.request_composer import ComposedLaunch
    from buildlimits.supervisor import Supervisor
    from buildlimits.supervisor_outcomes import OutcomeDependencies


def _supervisor(tmp_path: Path, **settings: object) -> SimpleNamespace:
    """Build the part of a supervisor ``build_shell`` reads, over a private runtime."""
    config = SupervisorConfig(
        socket_path=tmp_path / "runtime" / "supervisor.sock",
        kache_socket=tmp_path / "kache.sock",
        **typ.cast("dict[str, typ.Any]", settings),
    )
    return SimpleNamespace(
        metrics=mock.Mock(),
        _metric=mock.Mock(),
        admission=SimpleNamespace(counts=lambda: snapshot((), 0, 2)),
        settings=config,
        summaries=Summaries.from_setting(config.journal_success_records),
        groups=SimpleNamespace(
            labels=NO_LABELS, process_id=4242, oom_ranker=warning_ranker()
        ),
    )


def _compose(supervisor: SimpleNamespace, tmp_path: Path) -> ComposedLaunch:
    """Compose one request with whichever label source the supervisor chose."""
    rustc = concrete_rustc(tmp_path / "compiler")
    return supervisor.groups.labels.prepare_and_compose(
        (str(rustc), "-vV"), {}, "g1", "/"
    )


def test_a_configured_score_reaches_the_shim(tmp_path: Path) -> None:
    """The setting that ranks the launch child also ranks the miss compile."""
    supervisor = _supervisor(tmp_path, compiler_oom_score_adj=650)

    _, supervisor.groups.labels = wired(supervisor)

    assert _compose(supervisor, tmp_path).env[OOM_VARIABLE] == "650", (
        "the configured score, not the default, reaches the shim"
    )


@pytest.mark.parametrize(
    "settings",
    [
        {"cache_mode": "direct"},
        {"cache_mode": "kache"},
        {"cache_mode": "sccache", "compiler_oom_score_adj": 0},
    ],
    ids=["direct", "kache", "ranking-disabled"],
)
def test_no_shim_is_used_when_nothing_would_use_it(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    """Only a miss compile needs the shim; elsewhere the launch child suffices."""
    supervisor = _supervisor(tmp_path, **settings)

    _, supervisor.groups.labels = wired(supervisor)

    assert supervisor.groups.labels is NO_LABELS, "the compiler is left unwrapped"
    assert not (tmp_path / "runtime").exists(), "and nothing was created"


def _recorder_starts(_supervisor: object, *, dependencies: object) -> None:
    """Build a recording shell without resources, as the real one would."""


def _wire_recorder(
    supervisor: SimpleNamespace, recorder: cabc.Callable[..., None]
) -> LabelSetup | None:
    """Install the real label source with a resource-free recorder double.

    Returns
    -------
    LabelSetup | None
        The setup ``start_labels`` takes for that source.
    """
    with mock.patch.object(supervisor_outcomes, "OutcomeShell", recorder):
        wiring, setup = outcome_wiring(typ.cast("Supervisor", supervisor), Journal())
    supervisor.groups.labels = wiring.labels
    return setup


@pytest.mark.parametrize(
    ("mode", "recorder", "is_labelled"),
    [
        ("off", _recorder_starts, False),
        ("record", _recorder_starts, True),
        ("record", mock.Mock(side_effect=RuntimeError("recorder cannot start")), False),
    ],
    ids=["recorder-off", "recorder-starts", "recorder-fails"],
)
def test_recording_keeps_the_ranking_and_adds_a_marker_only_while_it_works(
    tmp_path: Path,
    mode: str,
    recorder: cabc.Callable[..., None],
    *,
    is_labelled: bool,
) -> None:
    """Losing outcome recording must not cost the miss compile its rank."""
    supervisor = _supervisor(tmp_path, cache_mode="sccache", cache_outcomes=mode)

    _wire_recorder(supervisor, recorder)
    plan = _compose(supervisor, tmp_path)

    assert plan.env[OOM_VARIABLE] == "800", "the miss compile is ranked either way"
    assert plan.is_labelled is is_labelled, plan
    assert (MARKER_VARIABLE in plan.env) is is_labelled, (
        "only a working recorder labels the request"
    )


def test_marker_start_failure_preserves_ranking(tmp_path: Path) -> None:
    """A marker directory failure may disable evidence only."""
    supervisor = _supervisor(tmp_path, cache_outcomes="record")
    observer = mock.Mock()
    supervisor.groups.oom_ranker = warning_ranker(failure_observer=observer)
    setup = _wire_recorder(supervisor, _recorder_starts)
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "markers").touch()
    supervisor.groups.labels = start_labels(supervisor.groups.labels, setup)
    launch = _compose(supervisor, tmp_path)
    assert launch.env[OOM_VARIABLE] == "800", launch.env
    assert MARKER_VARIABLE not in launch.env, launch.env
    Path(launch.env[OOM_REPORT_VARIABLE]).write_bytes(b"other\n")
    supervisor.groups.labels.report_refusals()
    observer.assert_called_once_with("other", 1)


def test_a_ranking_replacement_keeps_counting_in_the_recorders_tally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status reads the first source's tally, so the replacement must share it."""
    setup = LabelSetup(tmp_path, 650, 4242, mock.Mock(), mock.Mock(), mock.Mock())
    recording = recording_labels(setup)
    monkeypatch.setattr(recording, "start", mock.Mock(side_effect=OSError))

    replacement = start_labels(recording, setup)
    replacement.prepare_and_compose(("/usr/bin/true",), {}, "g1", "/")

    assert sum(recording.fallbacks.values()) == 1, "the recorder sees the fallback"


def test_the_composed_recorder_warns_through_the_given_journal(
    tmp_path: Path,
) -> None:
    """The journal built at the composition root reaches the recorder's port."""
    stream = io.StringIO()
    shells: list[cabc.Callable[[str], None]] = []

    def recorder(_supervisor: object, *, dependencies: OutcomeDependencies) -> None:
        """Keep the warning sink the shell was given."""
        shells.append(dependencies.warn)

    supervisor = _supervisor(tmp_path, cache_outcomes="record")
    with mock.patch.object(supervisor_outcomes, "OutcomeShell", recorder):
        outcome_wiring(typ.cast("Supervisor", supervisor), Journal(stream))
    (warn,) = shells
    warn("a result could not be read")

    assert stream.getvalue() == (
        f"{line_prefix(Priority.WARNING, stream)}build-limits-supervisor: "
        "a result could not be read\n"
    ), "one warning-priority line on the injected stream"


def test_the_composed_recorder_is_given_the_supervisors_policy(
    tmp_path: Path,
) -> None:
    """The shell is told what to summarize; it does not look for it."""
    given: list[object] = []

    def recorder(_supervisor: object, *, dependencies: OutcomeDependencies) -> None:
        """Keep the policy the shell was given."""
        given.append(dependencies.policy)

    supervisor = _supervisor(tmp_path, cache_outcomes="record")
    with mock.patch.object(supervisor_outcomes, "OutcomeShell", recorder):
        outcome_wiring(typ.cast("Supervisor", supervisor), Journal())

    assert given == [supervisor.summaries.policy], "supplied at composition"
