"""Regressions for kache evidence that cannot name its admitted writer."""

import json
import os
from pathlib import Path

import pytest
from kache_label_fixtures import KacheLabelWorld, format_event_time

from buildlimits.effects import Exit
from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import KacheLabels


@pytest.mark.parametrize(
    "scenario",
    [
        (
            (("", "local_hit", None), ("crate_b", "local_hit", None)),
            ("a", "b"),
            ("kache_ambiguous",) * 2,
            2,
        ),
        (
            (("", "local_hit", None), ("crate_b", "local_hit", None)),
            ("b", "a"),
            ("kache_ambiguous",) * 2,
            2,
        ),
        (
            (("crate_a", "local_hit", None), ("crate_b", "local_hit", None)),
            ("a", "b"),
            ("hit",) * 2,
            0,
        ),
        (
            (("crate_a", "miss", "/out/a"), ("crate_b", "miss", "/out/b")),
            ("a", "b"),
            ("miss",) * 2,
            0,
        ),
        (
            (("", "local_hit", None), ("crate_b", "miss", "/out/b")),
            ("a", "b"),
            ("kache_ambiguous",) * 2,
            2,
        ),
        (
            (("", "local_hit", None), ("crate_b", "miss", "/out/b")),
            ("b", "a"),
            ("kache_ambiguous",) * 2,
            2,
        ),
    ],
    ids=[
        "unnamed-hit-a-first",
        "unnamed-hit-b-first",
        "named-events",
        "named-misses",
        "unnamed-miss-a-first",
        "unnamed-miss-b-first",
    ],
)
def test_overlapping_different_crates_keep_evidence_attribution(
    tmp_path: Path,
    scenario: tuple[
        tuple[tuple[str, str, str | None], tuple[str, str, str | None]],
        tuple[str, str],
        tuple[str, str],
        int,
    ],
) -> None:
    """Unknown peers stay ambiguous while named events remain independent."""
    event_specs, completion_order, expected, remaining_events = scenario
    world = KacheLabelWorld(tmp_path)
    world.admit("a", "/out/a", name="crate_a")
    world.admit("b", "/out/b", name="crate_b")
    world.now += 0.5
    for name, result, out in event_specs:
        world.write(result, name=name, out=out)

    assert tuple(world.end(group) for group in completion_order) == expected, (
        "event attribution must not depend on which request ends first"
    )
    assert len(world.labels._tail.events) == remaining_events, (
        "only ambiguous evidence remains available for a later request"
    )


def test_initial_log_status_failure_withholds_old_event_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed startup boundary cannot turn a previous hit into this request's."""
    now = 1_800_000_000.0
    log = tmp_path / "events.jsonl"
    log.write_text(
        json.dumps({
            "ts": format_event_time(now - 0.5),
            "crate_name": "fixture",
            "result": "local_hit",
        })
        + "\n",
        encoding="utf-8",
    )
    original_stat = Path.stat
    initial_stat_failed = False

    def fail_initial_stat(
        path: Path, *, follow_symlinks: bool = True
    ) -> os.stat_result:
        """Fail only the first status lookup for the pre-existing event log."""
        nonlocal initial_stat_failed
        if path == log and not initial_stat_failed:
            initial_stat_failed = True
            raise PermissionError("initial event-log status is unavailable")
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fail_initial_stat)
    labels = KacheLabels(log, reader=OSFileReader(), clock=lambda: now, slack=1.0)
    labels.start()
    labels.compose_and_reserve(
        ("rustc", "--crate-name", "fixture", "--out-dir", "/out", "lib.rs"),
        {},
        "g1",
        "/work",
    )
    now += 0.5

    evidence = labels.take("g1", Exit(code=0, signal=None))

    assert initial_stat_failed, "the startup boundary was unknown"
    assert evidence is not None, "the admitted request was collected"
    assert evidence.verdict == "kache_evidence_missing", (
        "the old hit is outside a trustworthy startup boundary"
    )
    assert labels.evidence["read_errors"] == 1, "the initial failure remains visible"

    now += 2.0
    labels.compose_and_reserve(
        ("rustc", "--crate-name", "fixture", "--out-dir", "/out", "lib.rs"),
        {},
        "g2",
        "/work",
    )
    now += 0.25
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({
                "ts": format_event_time(now),
                "crate_name": "fixture",
                "result": "local_hit",
            })
            + "\n"
        )
    now += 0.25
    later_evidence = labels.take("g2", Exit(code=0, signal=None))

    assert later_evidence is not None, "a later request is still collected"
    assert later_evidence.verdict == "hit", "the recovered boundary is useful"
