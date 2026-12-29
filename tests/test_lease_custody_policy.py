"""Exercise custody policy using values independent of sockets and wire records."""

import ast
import typing as typ
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import lease_custody

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


@given(targets=st.integers(min_value=0, max_value=4096), strict=st.booleans())
def test_control_right_is_counted_once(targets: int, *, strict: bool) -> None:
    """A strict control right adds exactly one to any compiler-target budget."""
    assert lease_custody.descriptor_count(targets, strict=strict) == targets + strict, (
        "custody owns one extra descriptor regardless of the compiler target count"
    )


@pytest.mark.parametrize("cacheable", [False, True])
@pytest.mark.parametrize("strict", [False, True])
def test_strict_custody_excludes_detached_cache(
    *, cacheable: bool, strict: bool
) -> None:
    """Only ordinary cacheable requests may use detached work."""
    assert lease_custody.cache_permitted(cacheable=cacheable, strict=strict) == (
        cacheable and not strict
    ), "strict ownership must cover the real compiler"


def test_custody_policy_imports_no_adapter_or_transport() -> None:
    """The policy needs neither a wire record nor any host-operation module."""
    source = Path(lease_custody.__file__).read_text(encoding="utf-8")
    imports = [
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
    ]
    assert not any(name and name.startswith("buildlimits") for name in imports), (
        "custody policy uses explicit domain values and an injected operation"
    )


def test_refusal_tokens_and_operator_messages(snapshot: SnapshotAssertion) -> None:
    """Keep the bounded telemetry categories paired with their operator wording."""
    rows = [
        f"{refusal.value}: {refusal.message}"
        for refusal in lease_custody.CustodyRefusal
    ]
    assert len(rows) == 3, "the custody failure vocabulary has three bounded cases"
    assert "\n".join(rows) == snapshot, "report stable category and diagnostic pairs"
