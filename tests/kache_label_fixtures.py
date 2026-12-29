"""Shared fixtures for kache event-log label tests.

The world drives one label source with a private event log and controllable
clock. Keep it scoped to adapter tests that need real request/event ordering.
"""

import dataclasses as dc
import datetime as dt
import json
import typing as typ
from pathlib import Path

from request_helpers import launch_pending

from buildlimits.effects import Exit
from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import KacheLabels
from buildlimits.outcome_request_label import KacheEvidence

if typ.TYPE_CHECKING:
    from buildlimits.pending_request import Pending


_BASE = 1_800_000_000.0
_OK = Exit(code=0, signal=None)


def format_event_time(moment: float) -> str:
    """Format a time as kache does.

    Returns
    -------
    str
        The UTC event timestamp.
    """
    return dt.datetime.fromtimestamp(moment, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make_entry(group: str, out: str, name: str, cwd: str) -> Pending:
    """Build a pending kache request for one crate and output directory.

    Returns
    -------
    Pending
        The request with its group and working directory set.
    """
    entry = launch_pending((
        "rustc",
        "--crate-name",
        name,
        "--crate-type=rlib",
        "--emit=link,dep-info",
        "--out-dir",
        out,
        "lib.rs",
    ))
    entry.group_id = group
    entry.request = dc.replace(entry.request, cwd=cwd)
    return entry


class KacheLabelWorld:
    """A labeller over a private log and a settable clock."""

    def __init__(self, tmp_path: Path) -> None:
        """Start the clock at a fixed time over an absent log."""
        self.now = _BASE
        self.log = tmp_path / "events.jsonl"
        self.labels = KacheLabels(
            self.log, reader=OSFileReader(), clock=lambda: self.now, slack=1.0
        )
        self.labels.start()

    def admit(
        self, group: str, out: str, *, name: str = "fixture", cwd: str = "/work"
    ) -> Pending:
        """Plan one request and return its entry.

        Returns
        -------
        Pending
            The admitted request entry.
        """
        entry = make_entry(group, out, name, cwd)
        self.labels.compose_and_reserve(
            entry.request.argv, entry.request.env, entry.group_id, entry.request.cwd
        )
        return entry

    def write(
        self, result: str, *, name: str = "fixture", out: str | None = None
    ) -> None:
        """Append one event at the current time, rebuilding into ``out`` if given."""
        event: dict[str, object] = {
            "ts": format_event_time(self.now),
            "crate_name": name,
            "result": result,
        }
        if out is not None:
            event["rebuilt_paths"] = [str(Path(out) / f"lib{name}.rlib")]
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")

    def end(self, group: str) -> str | None:
        """Collect one group's evidence and return its verdict, or ``None``.

        Returns
        -------
        str | None
            The closed verdict, or ``None`` when the group was not planned.

        Raises
        ------
        AssertionError
            If the label source returns a shim result instead of kache evidence.
        """
        evidence = self.labels.take(group, _OK)
        if evidence is not None and not isinstance(evidence, KacheEvidence):
            raise AssertionError
        return None if evidence is None else evidence.verdict

    def run_alone(self, group: str, out: str, result: str | None) -> str | None:
        """Admit, optionally write one event, and end one request.

        Returns
        -------
        str | None
            The result for the request.
        """
        self.admit(group, out)
        self.now += 0.5
        if result is not None:
            self.write(result, out=out if result == "miss" else None)
        return self.end(group)


def admit_pair(world: KacheLabelWorld, *, write_misses: bool = False) -> None:
    """Admit two overlapping requests, optionally with distinct misses."""
    requests = (("a", "/out/a"), ("b", "/out/b"))
    for group, out in requests:
        world.admit(group, out)
    if write_misses:
        for _group, out in requests:
            world.write("miss", out=out)
