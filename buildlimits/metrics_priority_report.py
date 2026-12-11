"""Split request waits by priority class, once any record names a class.

The class is observation only: nothing here feeds back into admission. A window
recorded before the field existed has no class on any record, and then the
report keeps its earlier shape rather than inventing a split (ADR 014).
"""

import typing as typ

from buildlimits.metrics_records import Record, of_event, present_samples

if typ.TYPE_CHECKING:
    import collections.abc as cabc

CLASSES = ("gating", "ordinary")


def priority_sections(
    records: cabc.Sequence[Record],
    summarize: cabc.Callable[[cabc.Sequence[float]], dict[str, float | int | None]],
) -> dict[str, object]:
    """Report finished counts and wait percentiles for each priority class.

    Parameters
    ----------
    records : Sequence[Record]
        Trusted supervisor records for the window.
    summarize : Callable[[Sequence[float]], dict[str, float | int | None]]
        The report's percentile function, injected to avoid a module cycle.

    Returns
    -------
    dict[str, object]
        A ``priority`` section, or an empty mapping when no finished request
        names a class.
    """
    finished = of_event(records, "request_finished")
    by_class = {
        name: tuple(r for r in finished if r.fields.get("priority_class") == name)
        for name in CLASSES
    }
    if not any(by_class.values()):
        return {}
    return {
        "priority": {
            "finished": {name: len(group) for name, group in by_class.items()},
            "wait_seconds": {
                name: summarize(present_samples(group, "wait_seconds"))
                for name, group in by_class.items()
            },
        }
    }
