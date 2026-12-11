"""Accepting a request tells admission whether it gates later compiles (#109)."""

import typing as typ
from types import SimpleNamespace

import pytest
from request_helpers import launch_pending

from buildlimits import supervisor_accept
from buildlimits.admission import Admission
from buildlimits.admission_selection import Priority


def _supervisor(admission: Admission, entry: object) -> SimpleNamespace:
    """Build the slice of a supervisor that ``accept`` touches."""
    return SimpleNamespace(
        listener=object(),
        status=None,
        requests=SimpleNamespace(accept=lambda *_: entry),
        admission=admission,
        _apply=lambda effects: None,
    )


@pytest.mark.parametrize(
    ("argv", "is_preferred"),
    [
        (("rustc", "--crate-type", "proc-macro", "m.rs"), True),
        (("rustc", "--crate-type=lib", "l.rs"), False),
    ],
)
def test_accept_marks_only_gating_requests_as_preferred(
    argv: tuple[str, ...], *, is_preferred: bool
) -> None:
    """The preference is derived from the request, never supplied by the caller."""
    admission = Admission(capacity=1, priority=Priority(max_bypass=2))
    entry = launch_pending(argv)

    supervisor_accept.accept(typ.cast("typ.Any", _supervisor(admission, entry)))

    assert (entry.request_id in admission.priority.preferred) is is_preferred, (
        "only a gating request is marked preferred"
    )
