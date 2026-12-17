"""Classification of a compile request as gating or ordinary (issue #109).

The vectors are the shapes Cargo and autocfg emit, so the classifier is judged
against the toolchain's behaviour rather than against its own grammar.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.priority_class import PriorityClass, classify

RUSTC = "/toolchain/bin/rustc"
OUT_DIR = "/work/target/debug/build/serde_json-abc/out"


def _cargo(name: str, source: str, crate_type: str, *extra: str) -> list[str]:
    """Return the argument vector Cargo builds for one unit."""
    return [
        RUSTC,
        "--crate-name",
        name,
        "--edition=2021",
        source,
        "--error-format=json",
        "--crate-type",
        crate_type,
        "--emit=dep-info,link",
        "-C",
        "embed-bitcode=no",
        *extra,
    ]


def _probe(*extra: str) -> list[str]:
    """Return an autocfg-style probe: source on stdin, output under OUT_DIR."""
    return [
        RUSTC,
        "--crate-name",
        "autocfg_1234_0",
        "--crate-type=lib",
        "--out-dir",
        OUT_DIR,
        "--emit=llvm-ir",
        *extra,
        "-",
    ]


def _stdout_probe(*extra: str) -> list[str]:
    """Return a rustix-style probe: source on stdin, output discarded to stdout."""
    return [
        RUSTC,
        "--crate-type=rlib",
        "--emit=metadata",
        "--target",
        "x86_64-unknown-linux-gnu",
        "-o",
        "-",
        "-D",
        "warnings",
        *extra,
        "-",
    ]


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        pytest.param(
            _cargo("serde_derive", "src/lib.rs", "proc-macro"),
            {},
            PriorityClass.GATING,
            id="proc-macro-separate-value",
        ),
        pytest.param(
            [RUSTC, "--crate-name", "m", "src/lib.rs", "--crate-type=proc-macro"],
            {},
            PriorityClass.GATING,
            id="proc-macro-equals-value",
        ),
        pytest.param(
            [RUSTC, "src/lib.rs", "--crate-type", "lib,proc-macro"],
            {},
            PriorityClass.GATING,
            id="proc-macro-in-a-list",
        ),
        pytest.param(
            ["/bin/sccache", *_cargo("serde_derive", "src/lib.rs", "proc-macro")],
            {},
            PriorityClass.GATING,
            id="proc-macro-behind-a-caller-cache",
        ),
        pytest.param(
            _cargo("build_script_build", "build.rs", "bin"),
            {},
            PriorityClass.GATING,
            id="build-script",
        ),
        pytest.param(
            _cargo("build_script_main", "tools/main.rs", "bin"),
            {},
            PriorityClass.GATING,
            id="custom-build-script-name",
        ),
        pytest.param(
            _stdout_probe("--emit", "link=-,metadata=../escape"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="split-emit-one-escape",
        ),
        pytest.param(
            [RUSTC, "--emit=metadata=" + OUT_DIR + "/a=b,link=-", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.GATING,
            id="explicit-destinations-only",
        ),
        pytest.param(
            [RUSTC, "--emit=metadata,link=-", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="implicit-destination-unknown",
        ),
        pytest.param(
            _stdout_probe("--crate-name", "@args.rsp"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="argument-file-as-operand",
        ),
        pytest.param(
            [
                RUSTC,
                "-L",
                "-",
                "--crate-type",
                "lib",
                "--out-dir",
                OUT_DIR,
                "src/lib.rs",
            ],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="search-path-is-not-stdin",
        ),
        pytest.param(
            _probe("-L", "-"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.GATING,
            id="search-path-and-stdin",
        ),
        pytest.param(
            _probe("--unknown"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="ambiguous-option-before-stdin",
        ),
        pytest.param(
            _probe("src/lib.rs"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="multiple-source-inputs",
        ),
        pytest.param(_probe(), {"OUT_DIR": OUT_DIR}, PriorityClass.GATING, id="probe"),
        pytest.param(
            _probe("--emit=metadata=/tmp/probe.rmeta"),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="explicit-emit-escapes",
        ),
        pytest.param(
            _probe("--cap-lints=allow"),
            {"OUT_DIR": OUT_DIR + "/"},
            PriorityClass.GATING,
            id="probe-with-a-trailing-slash-out-dir",
        ),
        pytest.param(
            _stdout_probe(),
            {"OUT_DIR": OUT_DIR},
            PriorityClass.GATING,
            id="stdout-probe",
        ),
        pytest.param(
            _stdout_probe("--cap-lints=allow", "--edition=2021"),
            {"OUT_DIR": OUT_DIR, "TARGET": "x86_64-unknown-linux-gnu"},
            PriorityClass.GATING,
            id="stdout-probe-with-more-flags",
        ),
        pytest.param(
            [RUSTC, "--emit=metadata", "-o", OUT_DIR + "/probe.rmeta", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.GATING,
            id="probe-output-file-under-out-dir",
        ),
        pytest.param(
            _stdout_probe(),
            {},
            PriorityClass.ORDINARY,
            id="stdout-probe-without-an-out-dir-variable",
        ),
        pytest.param(
            [RUSTC, "--emit=metadata", "-o", "/not/out/dir/probe.rmeta", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="probe-output-file-outside-out-dir",
        ),
        pytest.param(
            [RUSTC, "--crate-type=rlib", "--emit=metadata", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="stdin-compile-with-no-stated-destination",
        ),
        pytest.param(
            [*_stdout_probe()[:-1], "--out-dir", "/not/out/dir", "-"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="stdout-output-but-out-dir-elsewhere",
        ),
        pytest.param(
            [RUSTC, "--crate-type=rlib", "-o", "-", "src/lib.rs"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="stdout-output-of-a-source-file",
        ),
        pytest.param(
            [RUSTC, "--emit=metadata", "-o"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="output-flag-missing-its-value",
        ),
        pytest.param(
            _cargo("serde", "src/lib.rs", "lib"),
            {},
            PriorityClass.ORDINARY,
            id="ordinary-library",
        ),
        pytest.param(
            _cargo("app", "src/main.rs", "bin"),
            {},
            PriorityClass.ORDINARY,
            id="ordinary-binary",
        ),
        pytest.param(
            _cargo("build_script_helper", "src/lib.rs", "lib"),
            {},
            PriorityClass.ORDINARY,
            id="library-merely-named-like-a-build-script",
        ),
        pytest.param(
            _cargo("my_macros", "src/lib.rs", "rlib"),
            {},
            PriorityClass.ORDINARY,
            id="rlib-is-not-a-proc-macro",
        ),
        pytest.param(
            [RUSTC, "--crate-name", "proc_macro2", "src/lib.rs", "--crate-type=lib"],
            {},
            PriorityClass.ORDINARY,
            id="a-crate-name-containing-proc-macro",
        ),
        pytest.param(
            _probe(), {}, PriorityClass.ORDINARY, id="probe-without-an-out-dir-variable"
        ),
        pytest.param(
            _probe(),
            {"OUT_DIR": "/somewhere/else"},
            PriorityClass.ORDINARY,
            id="probe-writing-outside-out-dir",
        ),
        pytest.param(
            [
                RUSTC,
                "--crate-name",
                "x",
                "--crate-type=lib",
                "--out-dir",
                OUT_DIR + "-sibling",
                "-",
            ],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="out-dir-that-merely-shares-a-prefix",
        ),
        pytest.param(
            [RUSTC, "--crate-type=lib", "--out-dir", OUT_DIR, "src/lib.rs"],
            {"OUT_DIR": OUT_DIR},
            PriorityClass.ORDINARY,
            id="out-dir-compile-of-a-source-file",
        ),
        pytest.param(
            [RUSTC, "@/tmp/args.rsp", "--crate-type=proc-macro"],
            {},
            PriorityClass.ORDINARY,
            id="argument-file-fails-closed",
        ),
        pytest.param([], {}, PriorityClass.ORDINARY, id="empty-vector"),
        pytest.param(
            [RUSTC, "--crate-type"],
            {},
            PriorityClass.ORDINARY,
            id="flag-missing-its-value",
        ),
    ],
)
def test_classifies_what_cargo_and_autocfg_emit(
    argv: list[str], env: dict[str, str], expected: PriorityClass
) -> None:
    """Each recorded shape is gating or ordinary exactly as the grammar says."""
    assert classify(tuple(argv), env, "/work") == expected, "the class is as recorded"


def test_a_relative_out_dir_is_resolved_against_the_request_directory() -> None:
    """A probe naming its output relatively still lands under ``OUT_DIR``."""
    argv = (RUSTC, "--crate-type=lib", "--out-dir", "out", "-")

    env = {"OUT_DIR": "/work/out"}

    assert classify(argv, env, "/work") == PriorityClass.GATING, "under OUT_DIR"
    assert classify(argv, env, "/elsewhere") == PriorityClass.ORDINARY, "elsewhere"


@pytest.mark.parametrize("flag", ["--crate-name", "--out-dir", "-o"])
@pytest.mark.parametrize("kind", ["proc-macro", "bin", "lib"])
def test_singletons_apply_to_every_rule(flag: str, kind: str) -> None:
    """Duplicate singleton flags invalidate even an otherwise gating request."""
    name = "build_script_build"
    source = "-" if kind == "lib" else "src/lib.rs"
    argv = _cargo(
        name, source, kind, "--out-dir", OUT_DIR, "-o", "-", "--emit=metadata"
    )
    env = {"OUT_DIR": OUT_DIR}
    assert classify(argv, env, "/work") is PriorityClass.GATING, "valid repeated emit"
    duplicate = [*argv, flag, argv[argv.index(flag) + 1]]
    assert classify(duplicate, env, "/work") is PriorityClass.ORDINARY, "ambiguous flag"


_BENIGN_TYPES = st.sampled_from(["lib", "rlib", "bin", "cdylib", "staticlib", "dylib"])
_BENIGN_NAMES = st.from_regex(r"[a-z][a-z0-9_]{0,12}", fullmatch=True).filter(
    lambda name: not name.startswith("build_script_")
)
_FILLER = st.lists(
    st.sampled_from(["-Cdebuginfo=0", "--edition=2021", "-Copt-level=1", "-g"]),
    max_size=4,
)


@st.composite
def _ordinary_vectors(draw: st.DrawFn) -> list[str]:
    """Draw an argument vector with none of the three gating shapes."""
    crate_types = draw(st.lists(_BENIGN_TYPES, min_size=1, max_size=3))
    argv = [RUSTC, "--crate-name", draw(_BENIGN_NAMES), "src/lib.rs"]
    for crate_type in crate_types:
        argv += draw(
            st.sampled_from([
                ["--crate-type", crate_type],
                [f"--crate-type={crate_type}"],
            ])
        )
    argv += draw(_FILLER)
    if draw(st.booleans()):
        # A stdin compile that writes outside OUT_DIR is still ordinary.
        argv += ["--out-dir", "/not/the/out/dir", "-"]
    return argv


@given(_ordinary_vectors())
def test_a_vector_without_a_gating_shape_is_ordinary(argv: list[str]) -> None:
    """No benign combination of flags is promoted (the queue's fail-closed side)."""
    assert classify(tuple(argv), {"OUT_DIR": OUT_DIR}, "/work") == (
        PriorityClass.ORDINARY
    ), "no benign combination of flags is promoted"


@given(_ordinary_vectors(), st.data())
def test_a_proc_macro_flag_makes_any_vector_gating(
    argv: list[str], data: st.DataObject
) -> None:
    """Adding the proc-macro crate type at any position makes the request gating."""
    spelling = data.draw(
        st.sampled_from([["--crate-type", "proc-macro"], ["--crate-type=proc-macro"]])
    )
    # Only the boundaries that cannot split a flag from its value: the front
    # (after the executable) and the back.
    position = data.draw(st.sampled_from([1, len(argv)]))
    marked = [*argv[:position], *spelling, *argv[position:]]

    assert classify(tuple(marked), {}, "/work") == PriorityClass.GATING, (
        "the proc-macro crate type decides the class wherever it appears"
    )


@given(
    st.lists(st.text(max_size=20), max_size=12), st.dictionaries(st.text(), st.text())
)
def test_classification_is_total(argv: list[str], env: dict[str, str]) -> None:
    """Any text vector classifies without raising."""
    assert classify(tuple(argv), env, "/work") in set(PriorityClass), (
        "every vector has a class"
    )
