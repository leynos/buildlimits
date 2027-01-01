"""Status documents for a stop that is taking long, with their summary lines."""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def stop_states(
    running: cabc.Mapping[str, object],
) -> dict[str, tuple[dict[str, object], str]]:
    """Build the states for each stage that a long stop reports.

    Parameters
    ----------
    running : Mapping[str, object]
        The group the stop is waiting for.

    Returns
    -------
    dict[str, tuple[dict[str, object], str]]
        The status document and expected summary line, by state name.
    """
    return {
        f"{stage}-stop": (
            {
                "capacity": 1,
                "held": 1,
                "healthy": True,
                "caching": True,
                "groups": [running],
                "stop_stage": stage,
            },
            (
                f"stop {stage}: waiting for compiler groups to finish accounting, and "
                "the journal names the counts"
            ),
        )
        for stage in ("slow", "blocked")
    }
