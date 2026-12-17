"""The generated compiler shim marks a real compile and changes nothing else.

The shim is the only per-request evidence sccache offers, so these tests run
the generated script itself, with a fake compiler standing in for rustc, rather
than reasoning about its text.
"""

import functools
import os
import stat
import subprocess
import tempfile
import typing as typ
from pathlib import Path

import hypothesis
import pytest
from hypothesis import strategies as st
from outcome_test_helpers import outcome_module
from rustup_proxy_support import make_rustup_proxy

MARKER_VARIABLE = "BUILD_LIMITS_REQUEST_MARKER"

# The fake compiler records its argv one argument per line, its environment
# and the stdin it was given, then reproduces a chosen status and streams.
_FAKE_COMPILER = """#!/bin/sh
out="${FAKE_COMPILER_RECORD:?}"
: > "$out.argv"
for argument in "$@"; do printf '%s\\n' "$argument" >> "$out.argv"; done
env > "$out.env"
printf '%s\\n' "$0" > "$out.self"
printf 'compiler-stdout' ; printf 'compiler-stderr' >&2
exit "${FAKE_COMPILER_STATUS:-0}"
"""


# Loaded lazily by name, as the other outcome tests do.
_shim = functools.partial(outcome_module, "compiler_shim")


def _fake_compiler(root: Path, name: str = "rustc") -> Path:
    """Write an executable fake compiler under ``root`` and return its path."""
    directory = root / name.replace("/", "_")
    directory.mkdir(parents=True)
    path = directory / "rustc"
    path.write_text(_FAKE_COMPILER, encoding="utf-8")
    path.chmod(0o755)
    return path


class _Fake(typ.NamedTuple):
    """Where the fake compiler records a call and what status it exits with."""

    record: Path
    status: int = 0


def _run_shim(
    shim: Path,
    arguments: list[str],
    *,
    marker: Path | None,
    fake: _Fake,
) -> subprocess.CompletedProcess[str]:
    """Run an installed shim with a request marker and the fake compiler's knobs."""
    environment = {
        "PATH": os.environ["PATH"],
        "FAKE_COMPILER_RECORD": str(fake.record),
        "FAKE_COMPILER_STATUS": str(fake.status),
    }
    if marker is not None:
        environment[MARKER_VARIABLE] = str(marker)
    return subprocess.run(
        [str(shim), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _marker_text(shim: Path, arguments: list[str], tmp_path: Path) -> str:
    """Run the shim with a marker and return what it wrote there."""
    marker = tmp_path / "marker"
    _run_shim(shim, arguments, marker=marker, fake=_Fake(tmp_path / "record"))
    return marker.read_text(encoding="utf-8")


@pytest.fixture
def installed(tmp_path: Path) -> tuple[Path, Path]:
    """Install a shim over a fake compiler; return the shim and the compiler."""
    compiler = _fake_compiler(tmp_path / "toolchains", "stable")
    shim = _shim().install_shim(tmp_path / "shims", str(compiler))
    return shim, compiler


class _Pair(typ.NamedTuple):
    """Two toolchains' compilers and the shims installed over them."""

    compilers: tuple[Path, Path]
    shims: tuple[Path, Path]
    root: Path


def _two_shims(tmp_path: Path) -> _Pair:
    """Install one shim over each of two distinct fake toolchains."""
    root = tmp_path / "shims"
    stable = _fake_compiler(tmp_path / "toolchains", "stable")
    nightly = _fake_compiler(tmp_path / "toolchains", "nightly")
    shims = (
        _shim().install_shim(root, str(stable)),
        _shim().install_shim(root, str(nightly)),
    )
    return _Pair((stable, nightly), shims, root)


def test_two_toolchains_get_distinct_shim_paths(tmp_path: Path) -> None:
    """One shim path would serve one toolchain's artefacts to another.

    sccache caches a compiler by path, so the path must differ per concrete
    compiler. This is the cross-toolchain hit the spike measured.
    """
    (one, two), root = _two_shims(tmp_path).shims, tmp_path / "shims"

    assert one != two, "each concrete compiler has its own shim path"
    assert one.name == two.name == "rustc", "the compiler's own name is kept"
    assert one.parent.parent == root and two.parent.parent == root, (
        "both live directly under the shim root"
    )


def test_each_shim_runs_only_its_own_compiler(tmp_path: Path) -> None:
    """Two shims never cross over, whatever the request environment holds."""
    pair = _two_shims(tmp_path)
    (first, second), (one, two) = pair.compilers, pair.shims

    _run_shim(one, ["--version"], marker=None, fake=_Fake(tmp_path / "one"))
    _run_shim(two, ["--version"], marker=None, fake=_Fake(tmp_path / "two"))

    ran_first = (tmp_path / "one.self").read_text(encoding="utf-8").strip()
    ran_second = (tmp_path / "two.self").read_text(encoding="utf-8").strip()
    assert ran_first == str(first), "the first shim ran the first compiler"
    assert ran_second == str(second), "the second shim ran the second compiler"


def test_a_rustup_proxy_is_never_wrapped(tmp_path: Path) -> None:
    """Sccache sees through a proxy shim, so every miss would look like a hit."""
    proxy = make_rustup_proxy(tmp_path)

    assert _shim().is_rustup_proxy(proxy), "a symlink to rustup is a proxy"
    with pytest.raises(_shim().ShimError):
        _shim().install_shim(tmp_path / "shims", str(proxy))
    assert not (tmp_path / "shims").exists() or not any(
        (tmp_path / "shims").iterdir()
    ), "no shim is created for a proxy"


def test_a_concrete_compiler_is_not_a_proxy(tmp_path: Path) -> None:
    """The proxy test does not misfire on an ordinary toolchain compiler."""
    compiler = _fake_compiler(tmp_path, "stable")

    assert not _shim().is_rustup_proxy(compiler), "a real compiler is concrete"


def test_installing_twice_reuses_the_shim_without_rewriting_it(
    tmp_path: Path,
) -> None:
    """A live shim is never rewritten in place."""
    compiler = _fake_compiler(tmp_path / "toolchains", "stable")
    root = tmp_path / "shims"
    first = _shim().install_shim(root, str(compiler))
    before = first.stat()

    second = _shim().install_shim(root, str(compiler))

    assert second == first, "the path is a function of the compiler"
    assert second.stat().st_ino == before.st_ino, "the file was not replaced"
    assert second.stat().st_mtime_ns == before.st_mtime_ns, "the file was not written"
    assert stat.S_IMODE(second.stat().st_mode) == 0o755, "the shim is executable"


def test_a_tampered_shim_is_refused_rather_than_reused(tmp_path: Path) -> None:
    """An existing file with unexpected bytes is never trusted as a shim."""
    compiler = _fake_compiler(tmp_path / "toolchains", "stable")
    root = tmp_path / "shims"
    shim = _shim().install_shim(root, str(compiler))
    shim.chmod(0o755)
    shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    with pytest.raises(_shim().ShimError):
        _shim().install_shim(root, str(compiler))


def test_install_leaves_no_temporary_files(tmp_path: Path) -> None:
    """The atomic install removes its staging file."""
    compiler = _fake_compiler(tmp_path / "toolchains", "stable")
    root = tmp_path / "shims"
    shim = _shim().install_shim(root, str(compiler))

    names = sorted(path.name for path in shim.parent.iterdir())

    assert names == ["rustc"], names


def test_the_shim_hands_the_compiler_everything_unchanged(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """Arguments, streams and the exit status are the compiler's own."""
    shim, _compiler = installed
    arguments = ["--out-dir", "a dir/with spaces", "-C", "x='y'", "$HOME", ""]

    completed = _run_shim(
        shim, arguments, marker=tmp_path / "marker", fake=_Fake(tmp_path / "record", 23)
    )

    recorded = (tmp_path / "record.argv").read_text(encoding="utf-8")
    assert recorded.split("\n")[:-1] == arguments, "every argument arrived intact"
    assert completed.returncode == 23, "the exit status is the compiler's"
    assert completed.stdout == "compiler-stdout", "standard output is untouched"
    assert completed.stderr == "compiler-stderr", "standard error is untouched"


def test_the_marker_is_removed_from_the_compilers_environment(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """A proc-macro or nested cargo under the compiler cannot see the marker."""
    shim, _compiler = installed

    _run_shim(
        shim,
        ["--out-dir", "o"],
        marker=tmp_path / "marker",
        fake=_Fake(tmp_path / "record"),
    )

    environment = (tmp_path / "record.env").read_text(encoding="utf-8")
    assert MARKER_VARIABLE not in environment, "the marker never reaches rustc"
    assert "FAKE_COMPILER_RECORD" in environment, "the rest of the environment does"


def test_a_probe_call_records_a_probe(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """A hashing probe proves the shim ran but is not a compile."""
    shim, _compiler = installed
    marker = tmp_path / "marker"

    _run_shim(
        shim,
        ["--out-dir", "o", "--print", "file-names"],
        marker=marker,
        fake=_Fake(tmp_path / "record"),
    )

    assert marker.read_text(encoding="utf-8").splitlines() == ["probe"], marker


def test_a_compile_call_records_the_callers_control_group(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """The compile line names where it ran, so an in-scope compile is told apart."""
    shim, _compiler = installed
    marker = tmp_path / "marker"
    own_cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8").strip()

    _run_shim(
        shim,
        ["--crate-name", "serde", "--out-dir", "o"],
        marker=marker,
        fake=_Fake(tmp_path / "record"),
    )

    lines = marker.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, lines
    assert lines[0].startswith("compile "), "a compile is recorded as such"
    assert own_cgroup.splitlines()[0] in lines[0], "it carries the control group"


def test_every_call_appends_so_one_request_accumulates_its_evidence(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """A request's two probes and its compile accumulate in one marker."""
    shim, _compiler = installed
    marker = tmp_path / "marker"
    calls = (
        ["--emit", "dep-info", "-o", "t/deps.d"],
        ["--out-dir", "o", "--print", "file-names"],
        ["--out-dir", "o", "--color", "always"],
    )

    for call in calls:
        _run_shim(shim, call, marker=marker, fake=_Fake(tmp_path / "record"))

    kinds = [line.split()[0] for line in marker.read_text().splitlines()]
    assert kinds == ["probe", "probe", "compile"], kinds


def test_a_missing_marker_variable_still_runs_the_compiler(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """Without a marker the shim is a plain pass-through."""
    shim, _compiler = installed

    completed = _run_shim(
        shim, ["--out-dir", "o"], marker=None, fake=_Fake(tmp_path / "record", 3)
    )

    assert completed.returncode == 3, "the compiler still ran and decided the status"


def test_an_unwritable_marker_fails_open(
    installed: tuple[Path, Path], tmp_path: Path
) -> None:
    """The shim must never stop a build because it cannot report."""
    shim, _compiler = installed

    completed = _run_shim(
        shim,
        ["--out-dir", "o"],
        marker=tmp_path / "no" / "such" / "dir" / "marker",
        fake=_Fake(tmp_path / "record", 5),
    )

    assert completed.returncode == 5, "the compiler ran despite the failed report"
    assert completed.stdout == "compiler-stdout", "and its output is intact"


_COMPILE_CALLS = (
    (["--out-dir", "o"], True),
    (["--out-dir=o"], True),
    (["--crate-name", "x", "--out-dir", "o", "--color", "always"], True),
    (["--out-dir", "o", "--print", "file-names"], False),
    (["--out-dir", "o", "--print=file-names"], False),
    (["--print=sysroot"], False),
    (["--emit", "dep-info", "-o", "t/deps.d"], False),
    (["-vV"], False),
    ([], False),
)


@pytest.mark.parametrize(("arguments", "is_compile"), _COMPILE_CALLS)
def test_the_compile_call_is_out_dir_without_print(
    arguments: list[str],
    *,
    is_compile: bool,
    installed: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """A real compile has ``--out-dir`` and no ``--print``; the script agrees."""
    wrote = _marker_text(installed[0], arguments, tmp_path)

    assert _shim().is_compile_call(arguments) is is_compile, arguments
    assert wrote.startswith("compile ") is is_compile, (arguments, wrote)


_ARGUMENT = st.sampled_from([
    "--out-dir",
    "--out-dir=x",
    "--print",
    "--print=sysroot",
    "--emit",
    "dep-info",
    "-C",
    "extra=1",
    "a b",
    "",
])


@hypothesis.settings(max_examples=40, deadline=None)
@hypothesis.given(st.lists(_ARGUMENT, max_size=6))
def test_the_python_rule_describes_the_script_for_any_argument_list(
    arguments: list[str],
) -> None:
    """The documented rule and the script cannot drift apart."""
    with tempfile.TemporaryDirectory() as raw:
        tmp_path = Path(raw)
        compiler = _fake_compiler(tmp_path / "toolchains", "stable")
        shim = _shim().install_shim(tmp_path / "shims", str(compiler))

        wrote = _marker_text(shim, arguments, tmp_path)

        expected = _shim().is_compile_call(arguments)
        assert wrote.startswith("compile ") is expected, arguments


def test_a_compiler_whose_identity_cannot_be_read_gets_no_shim_path(
    tmp_path: Path,
) -> None:
    """An unreadable compiler is an error, never a path keyed on a fixed token."""
    shim = _shim()

    with pytest.raises(shim.ShimError) as raised:
        shim.shim_path(tmp_path / "shims", str(tmp_path / "missing" / "rustc"))

    assert raised.value.reason == "shim_install_failed", raised.value.reason
