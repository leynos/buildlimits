"""``compose_launch`` records the labelling decision on the entry, once."""

import dataclasses as dc
import selectors
import typing as typ
from pathlib import Path

import pytest
from request_helpers import launch_pending

from buildlimits.config import SupervisorConfig
from buildlimits.group_compose import LaunchCommand, compose_launch
from buildlimits.groups import Groups
from buildlimits.request_composer import ComposedLaunch, Labelled, Unlabelled

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import RequestEvidence

_LABELLED = Labelled(
    ("/shims/rustc", "-vV"),
    {"BUILD_LIMITS_REQUEST_MARKER": "/m/1"},
    Path("/shims/rustc"),
    Path("/m/1"),
)
_UNLABELLED = Unlabelled(("rustc", "-vV"), {})


class _SpySource:
    """A label source that records each composition and answers a fixed launch."""

    fallbacks: typ.ClassVar[dict[str, int]] = {}

    def __init__(self, answer: ComposedLaunch) -> None:
        """Answer every composition with ``answer`` and start with no calls."""
        self.answer = answer
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

    def compose_and_reserve(
        self,
        argv: cabc.Sequence[str],
        _env: cabc.Mapping[str, str],
        group_id: str | None,
    ) -> ComposedLaunch:
        """Record the call and return the fixed answer."""
        self.calls.append((tuple(argv), group_id))
        return self.answer

    def start(self) -> None:
        """Prepare nothing."""

    def take(self, _group_id: str, _exit: Exit | None) -> RequestEvidence | None:
        """Report no evidence."""
        return None

    def discard(self, _group_id: str) -> None:
        """Forget nothing."""


def _groups(selector: selectors.BaseSelector, source: _SpySource) -> Groups:
    """Build groups over the default backend and the given label source."""
    groups = Groups(
        SupervisorConfig(), typ.cast("typ.Any", object()), selector, lambda: 0.0
    )
    groups.labels = source
    return groups


def _fields(entry: object) -> dict[str, object]:
    """Return a shallow copy of every field of a dataclass instance."""
    return {
        f.name: getattr(entry, f.name) for f in dc.fields(typ.cast("typ.Any", entry))
    }


@pytest.mark.parametrize(
    ("answer", "is_labelled"), [(_LABELLED, True), (_UNLABELLED, False)]
)
def test_compose_launch_sets_the_flag_from_the_returned_launch_and_nothing_else(
    selector: selectors.BaseSelector, answer: ComposedLaunch, *, is_labelled: bool
) -> None:
    """The source never sees the entry; the caller records the decision once."""
    source = _SpySource(answer)
    entry = launch_pending(("rustc", "-vV"), cacheable=True)
    entry.group_id = "g7"
    before = _fields(entry)

    compose_launch(_groups(selector, source), entry, cached=True)

    assert source.calls == [(("rustc", "-vV"), "g7")], "composed once, for its group"
    changed = {k for k, v in _fields(entry).items() if before[k] != v}
    expected = {"is_request_labelled"} if is_labelled else set()
    assert changed == expected, "only the named step may change the entry"
    assert entry.is_request_labelled is is_labelled, "the flag follows the launch"


def test_an_uncached_launch_composes_nothing_and_changes_nothing(
    selector: selectors.BaseSelector,
) -> None:
    """Without the cache there is nothing to reserve and nothing to record."""
    source = _SpySource(_LABELLED)
    entry = launch_pending(("rustc", "-vV"), cacheable=True)
    before = _fields(entry)

    compose_launch(_groups(selector, source), entry, cached=False)

    assert not source.calls, "no shim or marker is reserved for an uncached launch"
    assert _fields(entry) == before, "and the entry is untouched"


def test_launch_spec_is_a_pure_builder_of_the_composed_command(
    selector: selectors.BaseSelector,
) -> None:
    """Building the specification reserves nothing and changes nothing."""
    source = _SpySource(_LABELLED)
    entry = launch_pending(("rustc", "-vV"), cacheable=True)
    entry.group_id = "g7"
    before = _fields(entry)
    command = LaunchCommand(("/shims/rustc", "-vV"), {"K": "v"})

    spec = _groups(selector, source).launch_spec(entry, command)

    assert (spec.argv, spec.env) == (command.argv, command.env), "the command is used"
    assert not source.calls, "no shim or marker is reserved by the builder"
    assert _fields(entry) == before, "and the entry is untouched"


@pytest.mark.parametrize("cached", [True, False])
def test_the_adapters_resolution_note_never_reaches_the_launch_environment(
    selector: selectors.BaseSelector, *, cached: bool
) -> None:
    """The note is for the label source to count, not for the compiler to see."""
    source = _SpySource(
        Unlabelled(
            ("rustc", "-vV"), {"BUILD_LIMITS_COMPILER_UNRESOLVED": "x", "K": "v"}
        )
    )
    entry = launch_pending(
        ("rustc", "-vV"), {"BUILD_LIMITS_COMPILER_UNRESOLVED": "x", "K": "v"}
    )
    entry.group_id = "g7"

    command = compose_launch(_groups(selector, source), entry, cached=cached)

    assert command.env.get("K") == "v", "the rest of the environment is kept"
    assert "BUILD_LIMITS_COMPILER_UNRESOLVED" not in command.env, command.env
