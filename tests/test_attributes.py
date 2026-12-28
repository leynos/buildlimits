"""Tests for capturing and planning caller process attributes."""

import ast
import os
import resource
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from buildlimits import attribute_policy, attributes
from buildlimits.attribute_policy import at_most, plan_attributes, plan_limit
from buildlimits.attributes import AttributeCaptureError, capture, current_umask

limits = st.integers(min_value=attribute_policy.INFINITY, max_value=2**32)
_LIMIT_NAMES = ("RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE")
_LIMIT_PAIR = st.tuples(limits, limits)
_CALLER_LIMITS = st.dictionaries(
    st.sampled_from((*_LIMIT_NAMES, "RLIMIT_UNKNOWN")), _LIMIT_PAIR, max_size=4
)
_CURRENT_LIMITS = st.dictionaries(
    st.sampled_from(_LIMIT_NAMES), _LIMIT_PAIR, max_size=len(_LIMIT_NAMES)
)


@given(limits, limits, limits)
def test_at_most_is_transitive(first: int, second: int, third: int) -> None:
    """The wire-form order is transitive, with infinity greatest."""
    if at_most(first, second) and at_most(second, third):
        assert at_most(first, third), "at_most is transitive"


@given(limits, limits, limits)
def test_planned_hard_limit_is_never_raised(soft: int, hard: int, current: int) -> None:
    """The launch child never asks for a hard limit above its own."""
    try:
        _soft, planned = plan_limit((soft, hard), (0, current))
    except attribute_policy.AttributeRefusalError:
        assert not at_most(soft, hard if at_most(hard, current) else current), (
            "a refusal only happens when the soft limit is unreachable"
        )
        return
    assert at_most(planned, current), "the planned hard limit is never raised"


@settings(max_examples=100, deadline=None)
@given(
    caller=st.builds(
        attribute_policy.ProcessAttributes,
        umask=st.integers(min_value=0, max_value=0o7777),
        nice=st.integers(min_value=-20, max_value=19),
        rlimits=_CALLER_LIMITS,
    ),
    current_nice=st.integers(min_value=-20, max_value=19),
    current_limits=_CURRENT_LIMITS,
)
@example(
    caller=attribute_policy.ProcessAttributes(umask=0o1022, nice=0, rlimits={}),
    current_nice=0,
    current_limits={},
)
def test_plan_attributes_obeys_portable_reachability(
    caller: attribute_policy.ProcessAttributes,
    current_nice: int,
    current_limits: dict[str, tuple[int, int]],
) -> None:
    """Refuse unreachable inputs and preserve the caller's attainable settings."""
    should_refuse = caller.nice < current_nice or any(
        name not in current_limits
        or not at_most(soft, hard)
        or not at_most(soft, current_limits[name][1])
        for name, (soft, hard) in caller.rlimits.items()
    )
    if should_refuse:
        with pytest.raises(attribute_policy.AttributeRefusalError):
            plan_attributes(caller, current_nice, current_limits)
        return

    plan = plan_attributes(caller, current_nice, current_limits)
    assert plan.umask == caller.umask & 0o777, (
        "the wire mask contains only permission bits"
    )
    assert plan.nice == caller.nice, "a reachable priority is preserved"
    assert plan.rlimits.keys() == caller.rlimits.keys(), "all caller limits are planned"
    for name, (caller_soft, caller_hard) in caller.rlimits.items():
        current_hard = current_limits[name][1]
        planned_hard = (
            caller_hard if at_most(caller_hard, current_hard) else current_hard
        )
        planned_soft, actual_hard = plan.rlimits[name]
        assert planned_soft == caller_soft, "the caller soft limit is preserved"
        assert actual_hard == planned_hard, "the hard limit is capped to reachability"
        assert at_most(planned_soft, actual_hard), "soft never exceeds planned hard"


def test_higher_priority_than_the_supervisor_is_refused() -> None:
    """A caller that runs at a higher priority cannot be reproduced."""
    caller = attribute_policy.ProcessAttributes(umask=0o22, nice=-5, rlimits={})
    with pytest.raises(attribute_policy.AttributeRefusalError, match="priority"):
        plan_attributes(caller, current_nice=0, current_limits={})


def test_unknown_limits_are_refused() -> None:
    """A limit the launch child does not know is not silently dropped."""
    caller = attribute_policy.ProcessAttributes(
        umask=0o22, nice=0, rlimits={"RLIMIT_BOGUS": (1, 1)}
    )
    with pytest.raises(attribute_policy.AttributeRefusalError, match="unknown"):
        plan_attributes(caller, current_nice=0, current_limits={})


def test_a_restrictive_umask_is_carried() -> None:
    """The caller's umask reaches the plan unchanged."""
    caller = attribute_policy.ProcessAttributes(umask=0o077, nice=0, rlimits={})
    assert plan_attributes(caller, 0, {}).umask == 0o077, (
        "the umask is carried unchanged"
    )


def test_capture_reads_the_real_umask_without_changing_it() -> None:
    """The umask is read from /proc, not by setting it."""
    previous = os.umask(0o027)
    try:
        assert current_umask() == 0o027, "the umask is read correctly"
        assert capture().umask == 0o027, "the captured umask matches"
        assert os.umask(0o027) == 0o027, "reading the umask does not change it"
    finally:
        os.umask(previous)


class _Status:
    """A stand-in for ``/proc/self/status`` with fixed contents."""

    def __init__(self, text: str) -> None:
        """Hold the status text."""
        self.text = text

    def read_text(self, encoding: str) -> str:
        """Return the status text."""
        del encoding
        return self.text


@pytest.mark.parametrize(
    "status",
    ["Name:\tpython3\nPid:\t1\n", "Umask:\tnonsense\n"],
    ids=["missing", "malformed"],
)
def test_an_unreadable_umask_fails_the_capture(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Without a readable Umask field the capture fails; the umask is untouched."""
    previous = os.umask(0o027)
    try:
        monkeypatch.setattr(attributes, "Path", lambda _path: _Status(status))
        with pytest.raises(AttributeCaptureError, match="umask"):
            current_umask()
        assert os.umask(0o027) == 0o027, "a failed capture does not change the umask"
    finally:
        os.umask(previous)


def test_captured_limits_plan_against_themselves() -> None:
    """The adapter's own attributes are always reproducible by an equal process."""
    captured = capture()
    plan = plan_attributes(captured, captured.nice, captured.rlimits)
    assert plan.rlimits == captured.rlimits, (
        "an equal process reproduces its own limits"
    )


def test_attribute_policy_depends_only_on_portable_types() -> None:
    """A policy import cannot pull in a sampler or the child-launch path."""
    tree = ast.parse(Path(attribute_policy.__file__).read_text(encoding="utf-8"))
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    )
    assert imports <= {"collections.abc", "dataclasses", "typing"}, (
        "attribute planning requires only portable values and type definitions"
    )


def test_sampler_converts_native_infinity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise native conversion even on hosts where infinity already equals -1."""
    monkeypatch.setattr(resource, "RLIM_INFINITY", 999)

    def getrlimit(number: int) -> tuple[int, int]:
        """Return both infinite limits for NOFILE and a finite soft limit otherwise."""
        if number == resource.RLIMIT_NOFILE:
            return 999, 999
        return 42, 999

    monkeypatch.setattr(resource, "getrlimit", getrlimit)
    sampled = attributes.current_limits()
    assert sampled["RLIMIT_NOFILE"] == (
        attribute_policy.INFINITY,
        attribute_policy.INFINITY,
    ), "both native infinite limits use the portable infinity value"
    assert sampled["RLIMIT_FSIZE"] == (42, attribute_policy.INFINITY), (
        "a finite soft limit passes through while the hard limit is converted"
    )
    assert all(hasattr(resource, name) for name in sampled), "only supported limits"


def test_unreadable_process_status_fails_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fallback mask is invented when procfs denies the read."""

    def denied(_path: Path, *, encoding: str) -> str:
        """Simulate an inaccessible status file."""
        del encoding
        raise PermissionError

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(PermissionError):
        capture()
