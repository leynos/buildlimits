"""The shim composer and the marker collector work apart, sharing one counter."""

import os
from pathlib import Path

import pytest
from test_request_labels import _compiler

from buildlimits.effects import Exit
from buildlimits.request_collector import MarkerCollector
from buildlimits.request_composer import (
    FallbackPlan,
    Labelled,
    ShimComposer,
    Unlabelled,
    WrapPlan,
    locate,
)
from buildlimits.request_fallbacks import FallbackCounter
from buildlimits.request_labels import LabelPolicy, RequestLabels


class _Markers:
    """A marker source that records which groups asked for a path."""

    def __init__(self, root: Path) -> None:
        """Hand out paths under ``root``."""
        self.root = root
        self.asked: list[str] = []

    def clear_and_reserve(self, group_id: str) -> Path:
        """Record the request and return a path."""
        self.asked.append(group_id)
        return self.root / group_id


def _started_collector(tmp_path: Path) -> MarkerCollector:
    """Return a collector over a started marker directory under ``tmp_path``."""
    collector = MarkerCollector(tmp_path / "markers", 4242)
    collector.start()
    return collector


def test_the_composer_counts_a_refusal_and_asks_for_no_marker(tmp_path: Path) -> None:
    """A request it cannot wrap never reserves a marker."""
    counter = FallbackCounter()
    markers = _Markers(tmp_path)
    composer = ShimComposer(tmp_path / "shims", markers, counter)

    plan = composer.compose_and_reserve(("clippy-driver", "-vV"), {}, "g1", "/")

    assert isinstance(plan, Unlabelled), "fallback remains unwrapped"
    assert plan.reason == "compiler_unsupported", "carry the actual decision"
    assert counter.counts == {"compiler_unsupported": 1}, counter.counts
    assert not markers.asked, "no marker was reserved for an unlabelled request"


def test_the_composer_asks_the_source_for_exactly_one_marker(tmp_path: Path) -> None:
    """A wrapped request reports to the path the marker source chose."""
    markers = _Markers(tmp_path / "m")
    composer = ShimComposer(tmp_path / "shims", markers, FallbackCounter())

    plan = composer.compose_and_reserve(
        (str(_compiler(tmp_path, "stable")), "-vV"), {}, "g1", "/"
    )

    assert isinstance(plan, Labelled), "a concrete rustc is wrapped"
    assert plan.shim.is_file(), "the shim it names was installed"
    assert plan.argv[0] == str(plan.shim), "and replaces the compiler"
    assert markers.asked == ["g1"], markers.asked
    marker = plan.env["BUILD_LIMITS_REQUEST_MARKER"]
    assert marker == str(tmp_path / "m" / "g1"), marker
    assert plan.marker == tmp_path / "m" / "g1", "the result names the reservation"


def test_the_collector_owns_a_marker_from_reservation_to_removal(
    tmp_path: Path,
) -> None:
    """Evidence is collected once, and a discarded group leaves nothing."""
    collector = _started_collector(tmp_path)
    first = collector.clear_and_reserve("g1")
    first.write_text("probe\n", encoding="utf-8")
    second = collector.clear_and_reserve("g2")
    second.write_text("probe\n", encoding="utf-8")

    evidence = collector.take("g1", Exit(code=0))
    collector.discard("g2")

    assert evidence is not None, "g1 was labelled"
    assert evidence.marker == "probes_only", "its marker was read"
    assert collector.take("g1", Exit(code=0)) is None, "evidence is used once"
    assert not first.exists(), "a collected marker is removed"
    assert not second.exists(), "a discarded marker is removed unread"


def test_the_labels_report_the_counter_they_were_given(tmp_path: Path) -> None:
    """An injected counter is the one source the status line reads."""
    counter = FallbackCounter()
    labels = RequestLabels(
        tmp_path / "runtime", 4242, policy=LabelPolicy(fallbacks=counter)
    )
    labels.start()

    labels.prepare_and_compose(("clippy-driver",), {}, "g1", "/")

    assert dict(labels.fallbacks) == counter.counts, "one shared tally"
    assert counter.counts == {"compiler_unsupported": 1}, counter.counts


def test_reserving_a_marker_removes_a_stale_one_first(tmp_path: Path) -> None:
    """A leftover at the group's path is never read as the new request's evidence."""
    collector = _started_collector(tmp_path)
    stale = collector.clear_and_reserve("g1")
    stale.write_text("probe\ncompile 0::/server.service\n", encoding="utf-8")

    fresh = collector.clear_and_reserve("g1")

    assert fresh == stale, "the path is the group's own"
    assert not fresh.exists(), "the stale marker was removed by the reservation"


def test_an_unreadable_marker_is_unreported_by_the_collector(tmp_path: Path) -> None:
    """The collector owns the policy: a shim that wrote nothing proves nothing."""
    collector = _started_collector(tmp_path)
    collector.clear_and_reserve("g1")

    evidence = collector.take("g1", Exit(code=0))

    assert evidence is not None, "the group was labelled"
    assert (evidence.exit, evidence.marker) == ("ok", "unreported"), evidence


def _snapshot(root: Path) -> list[str]:
    """List everything under ``root``, or nothing when it does not exist."""
    return sorted(str(path) for path in root.rglob("*")) if root.exists() else []


def test_planning_changes_nothing_and_reports_the_decision(tmp_path: Path) -> None:
    """A query installs no shim, reserves no marker and counts no fallback."""
    counter = FallbackCounter()
    markers = _Markers(tmp_path / "m")
    composer = ShimComposer(tmp_path / "shims", markers, counter)
    wrapped = str(_compiler(tmp_path, "stable"))

    wrap = composer.inspect_request((wrapped, "-vV"), {}, "/")
    refused = composer.inspect_request(("clippy-driver", "-vV"), {}, "/")
    unresolved = composer.inspect_request(("/no/such/rustc", "-vV"), {}, "/")

    assert wrap == WrapPlan(Path(wrapped)), "a concrete rustc would be wrapped"
    assert refused == FallbackPlan("compiler_unsupported"), refused
    assert unresolved == FallbackPlan("compiler_unresolved"), unresolved
    assert _snapshot(tmp_path / "shims") == [], "no shim was installed"
    assert not markers.asked, "no marker was reserved"
    assert not counter.counts, "no fallback was counted by a query"


def test_the_label_source_hides_the_units_it_holds(tmp_path: Path) -> None:
    """Composition, not inheritance: the groups see only the source interface."""
    labels = RequestLabels(tmp_path / "runtime", 4242)

    assert not isinstance(labels, ShimComposer | MarkerCollector), type(labels)
    assert not hasattr(labels, "inspect_request"), "a query is not on the source"
    assert not hasattr(labels, "clear_and_reserve"), "nor is the marker reservation"


def test_locate_searches_the_default_path_when_the_request_names_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request with no ``PATH`` runs what ``os.defpath`` finds, not the adapter's."""
    private = _compiler(tmp_path / "adapter", "private")
    default = _compiler(tmp_path / "default", "stable")
    monkeypatch.setenv("PATH", str(private.parent))
    monkeypatch.setattr(os, "defpath", str(default.parent))

    cwd = str(tmp_path)
    assert locate("rustc", {}, cwd) == default, "the default path decides"
    assert locate("rustc", {"PATH": ""}, cwd) is None, "an empty PATH is the cwd"


def test_locate_anchors_relative_path_entries_at_the_requests_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PATH=toolchain/bin`` means the request's directory, not the supervisor's."""
    compiler = _compiler(tmp_path / "request", "toolchain")
    elsewhere = _compiler(tmp_path / "supervisor", "toolchain")
    monkeypatch.chdir(elsewhere.parent.parent)
    relative = str(compiler.parent.relative_to(tmp_path / "request"))

    found = locate("rustc", {"PATH": relative}, str(tmp_path / "request"))

    assert found == compiler, "the entry is resolved against the request's cwd"


def test_locate_reports_a_file_system_failure_instead_of_a_missing_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable path is not the same finding as no compiler."""
    compiler = _compiler(tmp_path, "stable")

    def refuse(self: Path, *_args: object, **_kwargs: object) -> os.stat_result:
        """Deny every ``stat`` call."""
        message = "permission denied"
        raise PermissionError(message)

    monkeypatch.setattr(Path, "stat", refuse)

    with pytest.raises(OSError, match="permission denied"):
        locate(str(compiler), {}, str(tmp_path))
    assert ShimComposer.inspect_request(
        (str(compiler), "-vV"), {}, str(tmp_path)
    ) == FallbackPlan("compiler_lookup_failed"), "and the plan names the cause"


def test_markers_are_named_for_the_process_the_collector_was_given(
    tmp_path: Path,
) -> None:
    """The process identifier is a parameter, so no ambient state names a marker."""
    collector = _started_collector(tmp_path)

    marker = collector.clear_and_reserve("g7")

    assert marker.name == "4242-g7", marker
