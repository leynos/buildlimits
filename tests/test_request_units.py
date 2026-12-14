"""The shim composer and the marker collector work apart, sharing one counter."""

from pathlib import Path

from test_request_labels import _compiler

from buildlimits.effects import Exit
from buildlimits.request_collector import MarkerCollector
from buildlimits.request_composer import ShimComposer
from buildlimits.request_fallbacks import FallbackCounter
from buildlimits.request_labels import RequestLabels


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
    collector = MarkerCollector(tmp_path / "markers")
    collector.start()
    return collector


def test_the_composer_counts_a_refusal_and_asks_for_no_marker(tmp_path: Path) -> None:
    """A request it cannot wrap never reserves a marker."""
    counter = FallbackCounter()
    markers = _Markers(tmp_path)
    composer = ShimComposer(tmp_path / "shims", markers, counter)

    plan = composer.compose(("clippy-driver", "-vV"), {}, "g1")

    assert not plan.is_labelled, "only rustc is wrapped"
    assert counter.counts == {"compiler_unsupported": 1}, counter.counts
    assert not markers.asked, "no marker was reserved for an unlabelled request"


def test_the_composer_asks_the_source_for_exactly_one_marker(tmp_path: Path) -> None:
    """A wrapped request reports to the path the marker source chose."""
    markers = _Markers(tmp_path / "m")
    composer = ShimComposer(tmp_path / "shims", markers, FallbackCounter())

    plan = composer.compose((str(_compiler(tmp_path, "stable")), "-vV"), {}, "g1")

    assert plan.is_labelled, "a concrete rustc is wrapped"
    assert markers.asked == ["g1"], markers.asked
    marker = plan.env["BUILD_LIMITS_REQUEST_MARKER"]
    assert marker == str(tmp_path / "m" / "g1"), marker


def test_the_collector_owns_a_marker_from_reservation_to_removal(
    tmp_path: Path,
) -> None:
    """Evidence is collected once, and a discarded group leaves nothing."""
    collector = _started_collector(tmp_path)
    first = collector.clear_and_reserve("g1")
    first.write_text("probe\n", encoding="utf-8")
    second = collector.clear_and_reserve("g2")
    second.write_text("probe\n", encoding="utf-8")

    evidence = collector.collect("g1", Exit(code=0))
    collector.discard("g2")

    assert evidence is not None, "g1 was labelled"
    assert evidence.marker == "probes_only", "its marker was read"
    assert collector.collect("g1", Exit(code=0)) is None, "evidence is used once"
    assert not first.exists(), "a collected marker is removed"
    assert not second.exists(), "a discarded marker is removed unread"


def test_the_labels_report_the_counter_they_were_given(tmp_path: Path) -> None:
    """An injected counter is the one source the status line reads."""
    counter = FallbackCounter()
    labels = RequestLabels(tmp_path / "runtime", fallbacks=counter)
    labels.start()

    labels.compose(("clippy-driver",), {}, "g1")

    assert labels.fallbacks is counter.counts, "one shared tally"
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

    evidence = collector.collect("g1", Exit(code=0))

    assert evidence is not None, "the group was labelled"
    assert (evidence.exit, evidence.marker) == ("ok", "unreported"), evidence
