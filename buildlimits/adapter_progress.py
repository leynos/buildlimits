"""Describe compiler progress without performing I/O.

Stage and ProgressEvent carry the observed phase and elapsed time. The
adapter observation boundary calls render to preserve the [rustc-heartbeat] and
[build-limits] prefixes for compatibility, following ADR 023 in
docs/adrs/adr-0023-compiler-progress.md.
"""

import dataclasses
import typing as typ

type Stage = typ.Literal[
    "waiting",
    "queued",
    "restarting",
    "busy",
    "admitted",
    "active",
    "finished",
    "failed",
    "cancelled",
]


@dataclasses.dataclass(frozen=True, slots=True)
class ProgressEvent:
    """One local observation, with elapsed whole seconds in the current phase."""

    stage: Stage
    label: str
    seconds: int
    ahead: int | None = None
    detail: str | None = None


def render(event: ProgressEvent) -> str | None:
    """Render a due pulse or notice, keeping ordinary transitions silent.

    Returns
    -------
    str | None
        The diagnostic or silence.

    Examples
    --------
    >>> render(ProgressEvent("active", "demo", 45))
    '[rustc-heartbeat] demo: still compiling after 45s'
    """
    label = "".join(c if c.isprintable() else "?" for c in event.label[:128])
    match event.stage:
        case "active":
            return f"[rustc-heartbeat] {label}: still compiling after {event.seconds}s"
        case "waiting":
            ahead = "" if event.ahead is None else f"{event.ahead} ahead, "
            return (
                f"[build-limits] {label}: waiting for {event.detail} "
                f"({ahead}{event.seconds}s)"
            )
        case "restarting":
            return "[build-limits] the supervisor is restarting; retrying admission"
        case "busy":
            return "[build-limits] waiting for descriptor headroom; retrying admission"
        case "admitted" if event.detail:
            return f"[build-limits] {label}: {event.detail}"
        case _:
            return None
