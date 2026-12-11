"""The supervisor composes the shim, collects evidence and labels a request."""

import contextlib
import dataclasses as dc
import datetime as dt
import selectors
import typing as typ
from pathlib import Path

from differential_trace_test_helpers import CompletingStatistics, cached_entry
from outcome_shell_test_support import (
    OutcomeWorldOptions,
    admitted_launch,
    make_outcome_world,
)
from outcome_test_helpers import outcome_module
from request_helpers import compose_spec, launch_pending

from buildlimits.config import SupervisorConfig
from buildlimits.effects import Exit
from buildlimits.groups import Groups
from buildlimits.outcome_record_format import OutcomeRecord
from buildlimits.outcome_request_label import RequestEvidence
from buildlimits.sccache import ManagedSccache
from buildlimits.supervisor_outcome_setup import GroupEnding

if typ.TYPE_CHECKING:
    from buildlimits.supervisor_outcomes import OutcomeShell

ADMITTED_AT = dt.datetime(2026, 12, 9, 9, 30, tzinfo=dt.UTC)
ENDED_AT = dt.datetime(2026, 12, 9, 9, 31, tzinfo=dt.UTC)


def _groups(selector: selectors.BaseSelector) -> Groups:
    """Build groups over a managed sccache backend and no user manager."""
    settings = SupervisorConfig(
        cache_mode="sccache",
        sccache_executable="/managed/sccache",
        sccache_socket=Path("/run/user/1/buildlimits/sccache.sock"),
    )
    backend = ManagedSccache(
        settings.sccache_unit,
        settings.sccache_socket,
        executable=settings.sccache_executable,
    )
    return Groups(
        settings, typ.cast("typ.Any", object()), selector, lambda: 0.0, backend
    )


def _concrete_rustc(root: Path) -> Path:
    """Create a concrete fake ``rustc`` and return its path."""
    path = root / "toolchain" / "bin" / "rustc"
    path.parent.mkdir(parents=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _composed(
    selector: selectors.BaseSelector,
    tmp_path: Path,
    argv: tuple[str, ...],
    *,
    has_labels: bool = True,
) -> tuple[typ.Any, typ.Any, Groups]:
    """Compose one cached launch and return its spec, entry and groups."""
    groups = _groups(selector)
    if has_labels:
        labels = outcome_module("request_labels").RequestLabels(
            tmp_path / "runtime", 4242
        )
        labels.start()
        groups.labels = labels
    entry = launch_pending(argv, cacheable=True)
    entry.group_id = "g7"
    return compose_spec(groups, entry, cached=True), entry, groups


def test_groups_compose_the_shim_between_sccache_and_the_arguments(
    selector: selectors.BaseSelector, tmp_path: Path
) -> None:
    """A cached launch runs ``sccache <shim> <args>`` with its marker variable."""
    rustc = _concrete_rustc(tmp_path)

    spec, entry, _ = _composed(
        selector, tmp_path, (str(rustc), "--crate-name", "serde")
    )

    assert spec.argv[0] == "/managed/sccache", "the managed client is still outermost"
    assert spec.argv[1] != str(rustc), "the compiler is the shim"
    assert spec.argv[2:] == ("--crate-name", "serde"), "the arguments are unchanged"
    assert "BUILD_LIMITS_REQUEST_MARKER" in spec.env, "the shim can report"
    assert entry.is_request_labelled, "the launch is recorded as request-labelled"


def test_an_unwrappable_compiler_is_left_for_the_counter_window(
    selector: selectors.BaseSelector, tmp_path: Path
) -> None:
    """The fallback leaves the composition exactly as it was before this change."""
    spec, entry, _ = _composed(selector, tmp_path, ("clippy-driver", "-vV"))

    assert spec.argv == ("/managed/sccache", "clippy-driver", "-vV"), spec.argv
    assert not entry.is_request_labelled, "the launch is windowed"
    assert "BUILD_LIMITS_REQUEST_MARKER" not in spec.env, "and carries no marker"


def test_a_group_without_labels_composes_as_before(
    selector: selectors.BaseSelector, tmp_path: Path
) -> None:
    """Recording off, or a non-sccache backend, never touches the compiler."""
    spec, entry, _ = _composed(
        selector, tmp_path, ("clippy-driver", "-vV"), has_labels=False
    )

    assert spec.argv == ("/managed/sccache", "clippy-driver", "-vV"), spec.argv
    assert not entry.is_request_labelled, "nothing is labelled without a source"


def test_groups_collect_evidence_for_a_labelled_group_only(
    selector: selectors.BaseSelector, tmp_path: Path
) -> None:
    """An ending reads and consumes its own marker."""
    rustc = _concrete_rustc(tmp_path)
    spec, _entry, groups = _composed(selector, tmp_path, (str(rustc), "-vV"))
    Path(spec.env["BUILD_LIMITS_REQUEST_MARKER"]).write_text("probe\nprobe\n")

    evidence = groups.labels.take("g7", Exit(code=0))

    assert isinstance(evidence, RequestEvidence), "the labelled group has evidence"
    assert (evidence.exit, evidence.marker) == ("ok", "probes_only"), evidence
    assert groups.labels.take("g8", Exit(code=0)) is None, "g8 was not labelled"


def _compiling_entry() -> typ.Any:  # ruff: ignore[any-type] - a Pending built for the shell.
    """Build a cached entry whose argv the parser predicts as a real compile."""
    entry = cached_entry()
    entry.request = dc.replace(
        entry.request,
        argv=(
            "rustc",
            "--crate-name=serde",
            "--crate-type=lib",
            "lib.rs",
            "--emit=link",
            "--out-dir",
            "target",
        ),
    )
    return entry


def _end_labelled_request(
    tmp_path: Path, marker: str, owned: contextlib.ExitStack
) -> tuple[typ.Any, OutcomeShell]:
    """Launch and end one request-labelled group with the given shim evidence."""
    world = make_outcome_world(
        tmp_path,
        OutcomeWorldOptions(
            statistics_port=CompletingStatistics(footprint="hit"),
            wall_clock=lambda: ENDED_AT,
        ),
    )
    shell = typ.cast("OutcomeShell", world.shell)
    # Owned before the shell is exercised, so a failed launch still closes it.
    owned.callback(shell.close, 0.1)
    shell.on_tick(0.0)  # the store salt arrives on a tick, and a row needs its key
    entry = _compiling_entry()
    entry.admitted_at = ADMITTED_AT
    entry.is_request_labelled = True
    launch = admitted_launch(world.admission, 1)
    entry.group_id = launch.group_id
    shell.launched(entry, launch.group_id)
    shell.emptied(
        GroupEnding(
            launch.group_id,
            is_cached=True,
            is_clean=True,
            evidence=outcome_module("outcome_request_label").RequestEvidence(
                exit="ok", marker=marker
            ),
        )
    )
    return world, shell


def test_the_shell_labels_a_request_from_its_ending(
    tmp_path: Path, owned: contextlib.ExitStack
) -> None:
    """A request-labelled launch is published with no statistics reading at all."""
    world, shell = _end_labelled_request(tmp_path, "server_compile", owned)
    shell.close(timeout=0.1)

    rows = [r for r in world.writer.records if isinstance(r, OutcomeRecord)]
    assert [(r.outcome, r.outcome_attribution) for r in rows] == [
        ("miss", "request")
    ], "the miss is labelled from the shim's evidence alone"
    assert rows[0].admitted_at == ADMITTED_AT, "the admission moment is kept"
    assert rows[0].observed_at == ENDED_AT, "dated when the ending was read"


def test_the_status_counts_labelled_outcomes_and_fallbacks(
    tmp_path: Path, owned: contextlib.ExitStack
) -> None:
    """An operator can see the label rate and why windows remain."""
    _world, shell = _end_labelled_request(tmp_path, "probes_only", owned)

    described = shell.describe()

    assert described["outcomes"] == 1, described
    assert described["labelled"] == 1, "a hit is a label"
    assert described["attributed"] == 1, "and it is attributed to its request"
