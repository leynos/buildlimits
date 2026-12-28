"""Record the outcome around placement without owning requests or admission.

The composition root supplies the span factory and stop observation. A failure
still closes the span while preserving the original exception.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class Span(typ.Protocol):
    """The bounded placement diagnostic, e.g. finish records a fixed outcome."""

    def finish(self, *, outcome: str, failure_category: str, stop_mode: str) -> None:
        """Finish a span with the placement result."""
        ...


def observe(
    action: cabc.Callable[[], tuple[str, str, str]],
    start: cabc.Callable[[str], Span | None] | None,
    stop_mode: cabc.Callable[[], str],
) -> None:
    """Run placement and close its span, e.g. release failure retains its label."""
    span = None if start is None else start("scope_placement")
    outcome, category = "failed", "internal_error"
    before = stop_mode()
    try:
        outcome, category, observed = action()
        before = max((before, observed), key=("none", "graceful", "immediate").index)
    finally:
        after = stop_mode()
        mode = max((before, after), key=("none", "graceful", "immediate").index)
        if span is not None:
            span.finish(outcome=outcome, failure_category=category, stop_mode=mode)
