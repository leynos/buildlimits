"""Verify priority classification across benign compiler option permutations.

Keep each option with its operand and the source last. The generated order
then varies the layout without changing the meaning of the compile.
"""

import itertools

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.priority_class import PriorityClass, classify


@pytest.mark.parametrize(
    ("compile_shape", "expected"),
    [
        (("derive", "proc-macro", "src/lib.rs"), PriorityClass.GATING),
        (("build_script_build", "bin", "build.rs"), PriorityClass.GATING),
        (("probe", "lib", "-"), PriorityClass.GATING),
        (("build_script_helper", "lib", "src/lib.rs"), PriorityClass.ORDINARY),
    ],
)
@given(order=st.permutations((0, 1, 2, 3, 4)))
def test_option_order_preserves_priority(
    compile_shape: tuple[str, str, str], expected: PriorityClass, order: list[int]
) -> None:
    """Each gating shape survives reordering and a named library stays ordinary."""
    name, kind, source = compile_shape
    options = (
        ("--crate-name", name),
        (f"--crate-type={kind}",),
        ("--out-dir", "out"),
        ("--emit=metadata",),
        ("-C", "debuginfo=0"),
    )
    flags = itertools.chain.from_iterable(options[index] for index in order)
    argv = ("rustc", *flags, source)
    assert classify(argv, {"OUT_DIR": "/work/out"}, "/work") is expected, (
        "moving complete options must preserve the compile class"
    )
