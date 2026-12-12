"""Reading, bounding and removing the per-request marker files."""

import functools
from pathlib import Path

import pytest
from outcome_test_helpers import outcome_module

SCOPE = "buildlimits-4242-g7.scope"
SERVER = "0::/user.slice/user@1000.service/app.slice/buildlimits-sccache.service"
IN_SCOPE = f"0::/user.slice/user@1000.service/buildlimits-compilers.slice/{SCOPE}"


# Loaded lazily by name, as the other outcome tests do.
_marker = functools.partial(outcome_module, "request_marker")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "unreported"),
        ("noise\n\n", "unreported"),
        ("probe\nprobe\n", "probes_only"),
        ("probe\n", "probes_only"),
        (f"probe\nprobe\ncompile {SERVER}\n", "server_compile"),
        (f"compile {SERVER}\n", "server_compile"),
        (f"probe\nprobe\ncompile {IN_SCOPE}\n", "scope_compile"),
        (f"compile {SERVER}\ncompile {IN_SCOPE}\n", "unreported"),
        ("compile\n", "unreported"),
        ("compile unknown\n", "unreported"),
    ],
)
def test_marker_text_is_classified_by_what_it_proves(text: str, expected: str) -> None:
    """Probes alone prove a hit, a remote compile a miss, and disagreement nothing."""
    assert _marker().parse_marker(text, SCOPE) == expected, text


def test_a_scope_name_that_is_a_prefix_does_not_match() -> None:
    """``g7`` must not claim a compile that ran in ``g77``'s scope."""
    other = IN_SCOPE.replace("-g7.scope", "-g77.scope")

    assert _marker().parse_marker(f"compile {other}\n", SCOPE) == "server_compile", (
        "only the exact scope unit is the group's own"
    )


def test_reading_a_marker_removes_it(tmp_path: Path) -> None:
    """A marker is single-use, so the directory stays bounded by live groups."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")
    path = markers.path_for("4242-g7")
    path.write_text("probe\nprobe\n", encoding="utf-8")

    assert markers.read("4242-g7", SCOPE) == "probes_only", "the report is read"
    assert not path.exists(), "the marker was removed once read"
    assert markers.read("4242-g7", SCOPE) == "unreported", "a second read is silent"


def test_a_missing_marker_is_unreported(tmp_path: Path) -> None:
    """A shim that never ran leaves no file, which is never a hit."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")

    assert markers.read("4242-g8", SCOPE) == "unreported", "a missing marker is silent"


def test_a_marker_is_read_only_up_to_its_bound(tmp_path: Path) -> None:
    """A runaway writer cannot make the supervisor read an unbounded file."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")
    path = markers.path_for("4242-g9")
    path.write_text("probe\n" * 100_000, encoding="utf-8")

    assert markers.read("4242-g9", SCOPE) == "unreported", (
        "a cut marker is incomplete evidence, never a hit"
    )
    assert not path.exists(), "an oversized marker is still removed"


def test_a_compile_beyond_the_bound_is_never_read_as_a_hit(tmp_path: Path) -> None:
    """Probes followed by a compile past the cut must not become ``probes_only``."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")
    path = markers.path_for("4242-g10")
    path.write_text("probe\n" * 100_000 + f"compile {SCOPE}\n", encoding="utf-8")

    assert markers.read("4242-g10", SCOPE) == "unreported", "the compile was cut off"


def test_the_directory_is_private_and_sweeps_leftovers(tmp_path: Path) -> None:
    """Start-up removes markers an earlier process left behind."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")
    first = markers.path_for("1-g1")
    first.write_text("probe\n", encoding="utf-8")
    second = markers.path_for("1-g2")
    second.write_text("probe\n", encoding="utf-8")

    removed = markers.sweep()

    assert removed == 2, "both leftovers were counted"
    assert not first.exists() and not second.exists(), "and removed"
    assert ((tmp_path / "markers").stat().st_mode & 0o777) == 0o700, "owner only"


def test_a_marker_name_cannot_escape_the_directory(tmp_path: Path) -> None:
    """The name is built from supervisor-owned values but is still checked."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")

    with pytest.raises(ValueError, match="marker name"):
        markers.path_for("../outside")
