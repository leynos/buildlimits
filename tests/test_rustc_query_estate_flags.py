"""Cargo target-information probes that carry the estate's build flags.

Regression coverage for issue #113: flags from ``RUSTFLAGS``, trybuild and
lint configuration reach Cargo's probe, and must not push it back into the
compile queue while the grammar still rejects anything that could compile.
"""

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from rustc_query_support import cargo_probe

from buildlimits.rustc_query import is_toolchain_query

_CAPTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "cargo_probe_captures.json").read_text(
        encoding="utf-8"
    )
)["probes"]
_RUSTC = "/toolchain/bin/rustc"


def _insert_flags(flags: list[str], target: str | None = None) -> list[str]:
    """Place ``flags`` where Cargo does, after ``--print=file-names``."""
    base = cargo_probe(target)
    split = base.index("--print=file-names") + 1
    return [*base[:split], *flags, *base[split:]]


def _is_exempt(arguments: list[str], prefix: tuple[str, ...] = (_RUSTC,)) -> bool:
    """Classify one probe argument vector behind ``prefix``."""
    return is_toolchain_query([*prefix, *arguments], {}, "/")


@pytest.mark.parametrize(
    "capture", _CAPTURES, ids=[capture["name"] for capture in _CAPTURES]
)
def test_captured_cargo_probes_are_exempt(capture: dict[str, object]) -> None:
    """Every argv captured from a real Cargo run skips admission."""
    argv = capture["argv"]
    assert isinstance(argv, list), "fixture argv is a list"
    assert is_toolchain_query(argv, {}, "/"), "captured probe needs no token"


@pytest.mark.parametrize(
    "prefix",
    [
        (_RUSTC,),
        ("clippy-driver", _RUSTC),
        ("sccache", _RUSTC),
        ("sccache", "clippy-driver", _RUSTC),
    ],
    ids=["rustc", "clippy", "sccache", "sccache-clippy"],
)
@pytest.mark.parametrize(
    "flags",
    [
        ["-D", "warnings"],
        ["-Dwarnings"],
        ["-W", "unused", "-Aclippy::all", "-F", "unsafe_code"],
        ["-D", "rust-2018-idioms"],
        ["--cap-lints", "allow"],
        ["--cap-lints=warn"],
        ["-Clink-arg=-fuse-ld=mold"],
        ["-C", "link-arg=-fuse-ld=mold"],
        ["-Clinker=clang", "-C", "linker=/usr/bin/clang"],
        ["-Zthreads=8"],
        ["-Z", "threads=1"],
        ["--cfg", "trybuild", "--cfg", 'feature="demo"', "--cfg=docsrs"],
        ["--verbose", "--diagnostic-width=140", "--diagnostic-width", "80"],
    ],
)
def test_each_estate_flag_family_is_exempt(
    prefix: tuple[str, ...], flags: list[str]
) -> None:
    """Each accepted flag family is exempt on its own, for every driver."""
    assert _is_exempt(_insert_flags(flags), prefix), "probe stays exempt"


@pytest.mark.parametrize(
    "flags",
    [
        ["--emit=link"],
        ["--emit", "metadata"],
        ["-o", "out"],
        ["--out-dir", "out"],
        ["lib.rs"],
        ["-", "-"],
        ["-D"],
        ["-D", "-"],
        ["-D", "--emit=link"],
        ["-Dwarn ings"],
        ["--cap-lints"],
        ["--cap-lints", "maybe"],
        # rustc 1.100.1 rejects these with "unknown lint level".
        ["--cap-lints", "forcewarn"],
        ["--cap-lints", "force-warn"],
        ["--cap-lints=expect"],
        ["-C"],
        ["-Clink-arg"],
        ["-Cprefer-dynamic"],
        ["-Ctarget-cpu=native"],
        ["-C", "instrument-coverage"],
        ["-Clinker"],
        ["-Zthreads"],
        ["-Zthreads="],
        ["-Zthreads=eight"],
        ["-Zthreads=8x"],
        ["-Zunpretty=hir"],
        ["-Zno-codegen"],
        ["-Z", "unstable-options"],
        ["--cfg"],
        ["--cfg", "feature=demo"],
        ["--cfg", 'a"b'],
        ["--cfg", "-Cprefer-dynamic"],
        ["--diagnostic-width=wide"],
        ["--print=link-args"],
        ["--print=native-static-libs"],
        ["--crate-type", "lib"],
        ["--test"],
        ["--extern", "dep=libdep.rlib"],
        ["@args.txt"],
    ],
)
def test_near_misses_with_estate_flags_stay_admitted(flags: list[str]) -> None:
    """Anything outside the reviewed families keeps the probe admitted."""
    assert not _is_exempt(_insert_flags(flags)), "unreviewed token needs admission"


@pytest.mark.parametrize("required", ["-", "--crate-name", "___", "--print=file-names"])
def test_estate_flags_do_not_replace_probe_identity(required: str) -> None:
    """Dropping any identifying token still queues, whatever flags remain."""
    arguments = _insert_flags(["-D", "warnings", "-Zthreads=8"])
    index = arguments.index(required)
    pruned = arguments[:index] + arguments[index + 1 :]
    assert not _is_exempt(pruned), "incomplete probe needs admission"


_LINT_NAMES = st.sampled_from([
    "warnings",
    "unused",
    "dead_code",
    "clippy::all",
    "rust-2018-idioms",
])
_ACCEPTED_FLAGS = st.one_of(
    st.builds(
        lambda flag, name: [flag, name],
        st.sampled_from(["-D", "-W", "-A", "-F"]),
        _LINT_NAMES,
    ),
    st.builds(
        lambda flag, name: [flag + name],
        st.sampled_from(["-D", "-W", "-A", "-F"]),
        _LINT_NAMES,
    ),
    st.builds(
        lambda level: ["--cap-lints", level],
        st.sampled_from(["allow", "warn", "deny", "forbid"]),
    ),
    st.builds(
        lambda value: [f"-Clink-arg={value}"],
        st.text("abc-=/.", min_size=1, max_size=12),
    ),
    st.builds(
        lambda value: ["-C", f"linker={value}"],
        st.text("abc/-.", min_size=1, max_size=12),
    ),
    st.builds(lambda count: [f"-Zthreads={count}"], st.integers(0, 256)),
    st.builds(
        lambda name: ["--cfg", name],
        st.sampled_from(["trybuild", "docsrs", 'feature="x"']),
    ),
    st.just(["--verbose"]),
    st.builds(lambda width: [f"--diagnostic-width={width}"], st.integers(1, 400)),
)
_REJECTED_TOKENS = st.sampled_from([
    ["--emit=link"],
    ["--emit=metadata"],
    ["-o", "out"],
    ["input.rs"],
    ["-Zunpretty=hir"],
    ["-Ctarget-cpu=native"],
    ["--print=link-args"],
    ["-Zthreads=x"],
    ["--cap-lints", "nope"],
])


@given(
    flags=st.lists(_ACCEPTED_FLAGS, max_size=6),
    target=st.one_of(st.none(), st.just("wasm32-wasip2")),
)
def test_any_mixture_of_accepted_flags_is_exempt(
    flags: list[list[str]], target: str | None
) -> None:
    """Accepted families compose freely without affecting recognition."""
    flat = [token for flag in flags for token in flag]
    assert _is_exempt(_insert_flags(flat, target)), "accepted mixture is exempt"


@given(
    flags=st.lists(_ACCEPTED_FLAGS, max_size=4),
    rejected=_REJECTED_TOKENS,
    position=st.integers(0, 4),
)
def test_one_rejected_token_anywhere_forces_admission(
    flags: list[list[str]], rejected: list[str], position: int
) -> None:
    """A single compile-capable token among accepted flags forces admission."""
    groups = list(flags)
    groups.insert(min(position, len(groups)), rejected)
    flat = [token for group in groups for token in group]
    assert not _is_exempt(_insert_flags(flat)), "rejected token needs admission"
