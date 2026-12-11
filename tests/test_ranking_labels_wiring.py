"""The supervisor routes sccache compiles through a ranking shim in every mode."""

import typing as typ
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from concrete_rustc import concrete_rustc

from buildlimits import supervisor_outcomes
from buildlimits.compiler_shim import MARKER_VARIABLE, OOM_VARIABLE
from buildlimits.config import SupervisorConfig
from buildlimits.request_labels import NO_LABELS, LabelPlan
from buildlimits.supervisor_outcome_setup import build_shell

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.supervisor import Supervisor


def _supervisor(tmp_path: Path, **settings: object) -> SimpleNamespace:
    """Build the part of a supervisor ``build_shell`` reads, over a private runtime."""
    config = SupervisorConfig(
        socket_path=tmp_path / "runtime" / "supervisor.sock",
        kache_socket=tmp_path / "kache.sock",
        **typ.cast("dict[str, typ.Any]", settings),
    )
    return SimpleNamespace(settings=config, groups=SimpleNamespace(labels=NO_LABELS))


def _compose(supervisor: SimpleNamespace, tmp_path: Path) -> LabelPlan:
    """Compose one request with whichever label source the supervisor chose."""
    rustc = concrete_rustc(tmp_path / "compiler")
    entry = SimpleNamespace(group_id="g1", request=SimpleNamespace(env={}))
    return supervisor.groups.labels.plan(entry, (str(rustc), "-vV"))


def test_sccache_without_recording_still_ranks_a_miss(tmp_path: Path) -> None:
    """The default configuration ranks the server's compiles, labelling none."""
    supervisor = _supervisor(tmp_path, cache_mode="sccache", cache_outcomes="off")

    build_shell(typ.cast("Supervisor", supervisor))
    plan = _compose(supervisor, tmp_path)

    assert plan.env[OOM_VARIABLE] == "800", plan.env
    assert MARKER_VARIABLE not in plan.env, "no marker without recording"
    assert not plan.is_labelled, "and no outcome label"


def test_a_configured_score_reaches_the_shim(tmp_path: Path) -> None:
    """The setting that ranks the launch child also ranks the miss compile."""
    supervisor = _supervisor(tmp_path, compiler_oom_score_adj=650)

    build_shell(typ.cast("Supervisor", supervisor))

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

    build_shell(typ.cast("Supervisor", supervisor))

    assert supervisor.groups.labels is NO_LABELS, "the compiler is left unwrapped"
    assert not (tmp_path / "runtime").exists(), "and nothing was created"


def _recorder_starts(_supervisor: object) -> None:
    """Build a recording shell without resources, as the real one would."""


@pytest.mark.parametrize(
    ("recorder", "is_labelled"),
    [
        (_recorder_starts, True),
        (mock.Mock(side_effect=RuntimeError("recorder cannot start")), False),
    ],
    ids=["recorder-starts", "recorder-fails"],
)
def test_recording_keeps_the_ranking_and_adds_a_marker_only_while_it_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorder: cabc.Callable[[object], None],
    *,
    is_labelled: bool,
) -> None:
    """Losing outcome recording must not cost the miss compile its rank."""
    monkeypatch.setattr(supervisor_outcomes, "OutcomeShell", recorder)
    supervisor = _supervisor(tmp_path, cache_outcomes="record")

    build_shell(typ.cast("Supervisor", supervisor))
    plan = _compose(supervisor, tmp_path)

    assert plan.env[OOM_VARIABLE] == "800", "the miss compile is ranked either way"
    assert (MARKER_VARIABLE in plan.env) is is_labelled, (
        "only a working recorder labels the request"
    )
