"""Composing a cached request with its shim, and collecting its evidence."""

import typing as typ
from pathlib import Path

import pytest
from rustup_proxy_support import make_rustup_proxy

from buildlimits.effects import Exit
from buildlimits.request_collector import scope_unit
from buildlimits.request_labels import NO_LABELS, RequestLabels

if typ.TYPE_CHECKING:
    from buildlimits.request_composer import ComposedLaunch

SCRIPT = "#!/bin/sh\nexit 0\n"


def _compiler(root: Path, name: str, basename: str = "rustc") -> Path:
    """Create a concrete fake compiler and return its path."""
    directory = root / name / "bin"
    directory.mkdir(parents=True)
    path = directory / basename
    path.write_text(SCRIPT, encoding="utf-8")
    path.chmod(0o755)
    return path


def _labels(tmp_path: Path) -> RequestLabels:
    """Build the labeller over a private runtime directory."""
    labels = RequestLabels(tmp_path / "runtime", 4242)
    labels.start()
    return labels


def test_sccache_and_unlabelled_sources_use_the_counter_window(
    tmp_path: Path,
) -> None:
    """Only an event-log source bypasses window readings for every request."""
    assert _labels(tmp_path).is_windowed, "sccache can fall back per request"
    assert NO_LABELS.is_windowed, "unlabelled modes use the counter window"


def test_a_concrete_rustc_is_replaced_by_its_shim(tmp_path: Path) -> None:
    """The compiler is swapped; every other argument is the caller's own."""
    compiler = _compiler(tmp_path, "stable")
    labels = _labels(tmp_path)

    plan = labels.compose_and_reserve(
        (str(compiler), "--crate-name", "x"), {"A": "1"}, "g1", "/"
    )

    assert plan.is_labelled, "a concrete rustc is labelled per request"
    assert plan.argv[1:] == ("--crate-name", "x"), "the arguments are unchanged"
    assert plan.argv[0] != str(compiler), "the shim replaces the compiler"
    assert Path(plan.argv[0]).name == "rustc", "under the compiler's own name"
    assert plan.env["A"] == "1", "the environment is preserved"
    assert plan.env["BUILD_LIMITS_REQUEST_MARKER"].endswith("-g1"), plan.env


def test_the_marker_variable_cannot_be_hashed_by_sccache(tmp_path: Path) -> None:
    """Sccache hashes ``CARGO_*``; the marker must stay out of the cache key."""
    compiler = _compiler(tmp_path, "stable")

    plan = _labels(tmp_path).compose_and_reserve((str(compiler), "-vV"), {}, "g1", "/")

    added = set(plan.env) - set()
    assert all(not name.startswith("CARGO_") for name in added), added


def test_the_adapters_answer_is_wrapped_and_not_forwarded(tmp_path: Path) -> None:
    """A proxy argv is replaced by the concrete compiler the adapter resolved."""
    concrete = _compiler(tmp_path, "stable")
    labels = _labels(tmp_path)

    plan = labels.compose_and_reserve(
        ("/home/u/.cargo/bin/rustc", "-vV"),
        {"BUILD_LIMITS_COMPILER": str(concrete)},
        "g1",
        "/",
    )

    assert plan.is_labelled, "the resolved compiler is wrapped"
    assert "BUILD_LIMITS_COMPILER" not in plan.env, "the answer stays internal"


def test_two_toolchains_are_composed_with_distinct_shims(tmp_path: Path) -> None:
    """The cross-toolchain hit regression, at the composition boundary."""
    stable = _compiler(tmp_path, "stable")
    nightly = _compiler(tmp_path, "nightly")
    labels = _labels(tmp_path)

    one = labels.compose_and_reserve((str(stable), "-vV"), {}, "g1", "/")
    two = labels.compose_and_reserve((str(nightly), "-vV"), {}, "g2", "/")

    assert one.argv[0] != two.argv[0], "each toolchain keeps its own shim path"


def test_a_rustup_proxy_is_never_wrapped(tmp_path: Path) -> None:
    """The request falls back to the counter window with a closed reason."""
    proxy = make_rustup_proxy(tmp_path, SCRIPT)
    labels = _labels(tmp_path)

    plan = labels.compose_and_reserve((str(proxy), "-vV"), {}, "g1", "/")

    assert not plan.is_labelled, "a proxy is not wrapped"
    assert plan.argv == (str(proxy), "-vV"), "the request is untouched"
    assert "BUILD_LIMITS_REQUEST_MARKER" not in plan.env, "and carries no marker"
    assert labels.fallbacks == {"shim_is_proxy": 1}, labels.fallbacks


@pytest.mark.parametrize(
    ("argv", "env", "reason"),
    [
        (("clippy-driver", "-vV"), {}, "compiler_unsupported"),
        (("/no/such/rustc", "-vV"), {}, "compiler_unresolved"),
        (("rustc", "-vV"), {"PATH": "/no/such"}, "compiler_unresolved"),
    ],
)
def test_an_unwrappable_compiler_falls_back_with_a_closed_reason(
    argv: tuple[str, ...], env: dict[str, str], reason: str, tmp_path: Path
) -> None:
    """Every refusal to wrap is counted by cause."""
    labels = _labels(tmp_path)

    plan = labels.compose_and_reserve(argv, env, "g1", "/")

    assert not plan.is_labelled, argv
    assert labels.fallbacks == {reason: 1}, labels.fallbacks


def test_a_failed_install_falls_back_instead_of_failing_the_build(
    tmp_path: Path,
) -> None:
    """The shim directory being unusable must never stop a compile."""
    compiler = _compiler(tmp_path, "stable")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "shims").write_text("a file where the directory should be")
    labels = RequestLabels(runtime, 4242)
    labels.start()

    plan = labels.compose_and_reserve((str(compiler), "-vV"), {}, "g1", "/")

    assert not plan.is_labelled, "the request runs unlabelled"
    assert labels.fallbacks == {"shim_install_failed": 1}, labels.fallbacks


def _reported(tmp_path: Path, text: str) -> tuple[RequestLabels, Path]:
    """Label group ``g1``, let its shim write ``text``, and return the marker."""
    labels = _labels(tmp_path)
    plan = labels.compose_and_reserve(
        (str(_compiler(tmp_path, "stable")), "-vV"), {}, "g1", "/"
    )
    marker = Path(plan.env["BUILD_LIMITS_REQUEST_MARKER"])
    marker.write_text(text, encoding="utf-8")
    return labels, marker


def test_evidence_is_read_from_the_marker_and_the_exit(tmp_path: Path) -> None:
    """Probes alone with a clean exit are the evidence of a hit."""
    labels, _marker = _reported(tmp_path, "probe\nprobe\n")

    evidence = labels.take("g1", Exit(code=0))

    assert evidence is not None, "the group was labelled"
    assert (evidence.exit, evidence.marker) == ("ok", "probes_only"), evidence


@pytest.mark.parametrize(
    ("exit_", "expected"),
    [
        (Exit(code=0), "ok"),
        (Exit(code=1), "failed"),
        (Exit(signal=9), "failed"),
        (Exit(), "unknown"),
        (None, "unknown"),
    ],
)
def test_the_exit_is_classified_without_guessing(
    exit_: Exit | None, expected: str, tmp_path: Path
) -> None:
    """An ending the supervisor never saw is unknown, not a success."""
    compiler = _compiler(tmp_path, "stable")
    labels = _labels(tmp_path)
    labels.compose_and_reserve((str(compiler), "-vV"), {}, "g1", "/")

    evidence = labels.take("g1", exit_)

    assert evidence is not None, "the group was labelled"
    assert evidence.exit == expected, exit_


def test_a_group_that_was_not_labelled_has_no_evidence(tmp_path: Path) -> None:
    """A fallback launch is left to the window."""
    labels = _labels(tmp_path)

    assert labels.take("g9", Exit(code=0)) is None, "g9 never ran labelled"


def test_evidence_is_collected_once(tmp_path: Path) -> None:
    """Collecting forgets the group, so a repeat cannot publish a second label."""
    compiler = _compiler(tmp_path, "stable")
    labels = _labels(tmp_path)
    labels.compose_and_reserve((str(compiler), "-vV"), {}, "g1", "/")

    assert labels.take("g1", Exit(code=0)) is not None, "the first read has it"
    assert labels.take("g1", Exit(code=0)) is None, "and the second has none"


def test_the_scope_unit_names_the_supervisor_process_and_the_group() -> None:
    """The in-scope test compares against the real transient scope name."""
    unit = scope_unit("g7", 4242)

    assert unit == "buildlimits-4242-g7.scope", unit


def test_discarding_a_group_that_never_ran_removes_its_marker(tmp_path: Path) -> None:
    """A launch that failed leaves no marker behind, and no evidence to collect."""
    labels, marker = _reported(tmp_path, "probe\n")

    labels.discard("g1")

    assert not marker.exists(), "the unused marker is removed without being read"
    assert labels.take("g1", Exit(code=0)) is None, "and nothing is left to collect"


def test_constructing_the_labels_deletes_nothing_until_they_start(
    tmp_path: Path,
) -> None:
    """Sweeping is the supervisor's explicit start-up step, not a constructor effect."""
    markers = tmp_path / "runtime" / "markers"
    markers.mkdir(parents=True)
    leftover = markers / "1-g1"
    leftover.write_text("probe\n", encoding="utf-8")

    labels = RequestLabels(tmp_path / "runtime", 4242)
    assert leftover.exists(), "construction leaves an earlier run's marker alone"

    labels.start()
    assert not leftover.exists(), "start-up clears it"


def test_the_shared_never_labelling_source_cannot_gather_fallbacks() -> None:
    """One module-level instance serves every group, so its tally is read-only."""
    writable = typ.cast("dict[str, int]", NO_LABELS.fallbacks)

    with pytest.raises(TypeError):
        writable["shim_unavailable"] = 1

    assert not NO_LABELS.fallbacks, "nothing is ever composed, so nothing is counted"


def test_a_compiler_that_is_not_executable_is_counted_as_not_concrete(
    tmp_path: Path,
) -> None:
    """The shim's own refusal is reported by category, not as one generic reason."""
    compiler = _compiler(tmp_path, "stable")
    compiler.chmod(0o644)
    labels = _labels(tmp_path)

    plan = labels.compose_and_reserve((str(compiler), "-vV"), {}, "g1", "/")

    assert not plan.is_labelled, "an unusable compiler is not wrapped"
    assert labels.fallbacks == {"shim_not_concrete": 1}, labels.fallbacks


def _compose_noting(tmp_path: Path, note: str) -> tuple[RequestLabels, ComposedLaunch]:
    """Compose a real compiler's request that carries the adapter's ``note``.

    Returns
    -------
    tuple[RequestLabels, ComposedLaunch]
        The label source and what it composed.
    """
    labels = _labels(tmp_path)
    env = {"BUILD_LIMITS_COMPILER_UNRESOLVED": note}
    argv = (str(_compiler(tmp_path, "stable")), "-vV")
    return labels, labels.compose_and_reserve(argv, env, "g1", "/")


@pytest.mark.parametrize(
    "reason",
    ["proxy_unanswered", "proxy_answer_unusable", "toolchain_argument", "no_compiler"],
)
def test_the_reason_the_adapter_sent_is_counted_and_never_reaches_the_compiler(
    tmp_path: Path, reason: str
) -> None:
    """A proxy timeout is told apart from a missing compiler, without paths."""
    labels, plan = _compose_noting(tmp_path, reason)

    assert not plan.is_labelled, "the adapter could not name a compiler"
    assert labels.fallbacks == {reason: 1}, labels.fallbacks
    assert "BUILD_LIMITS_COMPILER_UNRESOLVED" not in plan.env, "the note is internal"


def test_a_reason_that_is_not_in_the_closed_set_is_ignored(tmp_path: Path) -> None:
    """Free-form text from a caller never becomes a counter key."""
    labels, plan = _compose_noting(tmp_path, "/home/x")

    assert plan.is_labelled, "an unknown note changes nothing"
    assert not labels.fallbacks, labels.fallbacks


def test_a_label_sources_fallbacks_cannot_be_written_through(tmp_path: Path) -> None:
    """The view follows later counts, but assigning through it fails."""
    labels = _labels(tmp_path)
    view = typ.cast("dict[str, int]", labels.fallbacks)

    labels.compose_and_reserve(("clippy-driver", "-vV"), {}, "g1", "/")

    assert dict(view) == {"compiler_unsupported": 1}, "the view stays live"
    with pytest.raises(TypeError):
        view["compiler_unsupported"] = 0


def test_no_labels_preserves_the_request_without_creating_evidence() -> None:
    """A disabled recorder leaves every compiler and its environment alone."""
    argv = ("rustc", "--crate-name", "fixture")
    env = {"KACHE_RUNTIME_DIR": "/custom"}
    NO_LABELS.start()

    plan = NO_LABELS.compose_and_reserve(argv, env, "g1", "/")

    assert (plan.argv, plan.env) == (argv, env), "keep the launch intact"
    assert not plan.is_labelled, "no source will provide evidence"
    assert NO_LABELS.take("g1", Exit(code=0)) is None, "no synthetic evidence"
    assert not NO_LABELS.evidence, "disabled recording has no event counts"
