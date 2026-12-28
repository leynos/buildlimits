"""Tests for capturing and planning caller process attributes."""

import ast
import os
import resource
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from buildlimits import attribute_policy, attributes
from buildlimits.attribute_policy import (
    at_most,
    omitted_limit_names,
    omitted_limit_warning,
    plan_attributes,
    plan_limit,
)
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


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (5, attribute_policy.INFINITY, True),
        (attribute_policy.INFINITY, 5, False),
        (attribute_policy.INFINITY, attribute_policy.INFINITY, True),
    ],
    ids=["finite-to-infinity", "infinity-to-finite", "infinity-to-infinity"],
)
def test_at_most_orders_infinity_above_finite_limits(
    left: int, right: int, expected: bool
) -> None:
    """The portable infinity sentinel compares above finite limits."""
    assert at_most(left, right) is expected, "infinity keeps its boundary order"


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


def test_capture_includes_process_niceness(monkeypatch: pytest.MonkeyPatch) -> None:
    """The capture carries the niceness returned by the process sampler."""
    monkeypatch.setattr(attributes, "current_umask", lambda: 0o027)
    monkeypatch.setattr(attributes, "current_limits", lambda: {})
    monkeypatch.setattr(attributes.os, "getpriority", lambda _which, _process: 7)

    captured = capture()

    assert captured.nice == 7, "capture preserves the sampled process niceness"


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


def test_sample_compile_context_reads_nice_and_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request sample carries current nice and supported limits together."""
    current_limits = {"RLIMIT_NOFILE": (64, 128)}
    nice_reads: list[tuple[int, int]] = []

    def getpriority(which: int, process: int) -> int:
        """Return a controlled supervisor niceness sample."""
        nice_reads.append((which, process))
        return 3

    monkeypatch.setattr(attributes, "current_limits", lambda: current_limits)
    monkeypatch.setattr(attributes.os, "getpriority", getpriority)

    context = attributes.sample_compile_context()

    assert context.current_nice == 3, "the process niceness is sampled"
    assert context.current_limits == current_limits, "limits share the sample"
    assert nice_reads == [(os.PRIO_PROCESS, 0)], "the current process is sampled once"


def test_omitted_limit_names_are_sorted_sampled_names() -> None:
    """Only sampled limits absent from the caller are returned, in order."""
    supplied = {"RLIMIT_NOFILE", "RLIMIT_DATA"}
    sampled = {"RLIMIT_STACK", "RLIMIT_NOFILE", "RLIMIT_CORE"}
    assert omitted_limit_names(supplied, sampled) == (
        "RLIMIT_CORE",
        "RLIMIT_STACK",
    ), "only omitted names are returned in stable order"


def test_omitted_limit_warning_is_stable_and_conditional() -> None:
    """The pure diagnostic names omissions and limits its inheritance claim."""
    assert omitted_limit_warning(("RLIMIT_STACK", "RLIMIT_CORE")) == (
        "caller attributes incomplete: 2 resource limit(s): RLIMIT_CORE, "
        "RLIMIT_STACK; omitted limits will inherit supervisor values "
        "if admission succeeds"
    ), "the warning lists sorted names and qualifies successful admission"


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
