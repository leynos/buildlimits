"""Reading, bounding and removing the per-request marker files."""

import functools
import os
import typing as typ
from pathlib import Path

import pytest
from outcome_test_helpers import outcome_module

if typ.TYPE_CHECKING:
    from buildlimits.request_marker import MarkerDirectory

SCOPE = "buildlimits-4242-g7.scope"
SERVER = "0::/user.slice/user@1000.service/app.slice/buildlimits-sccache.service"
IN_SCOPE = f"0::/user.slice/user@1000.service/buildlimits-compilers.slice/{SCOPE}"


# Loaded lazily by name, as the other outcome tests do.
_marker = functools.partial(outcome_module, "request_marker")


def _written(markers: MarkerDirectory, name: str, text: str) -> Path:
    """Write ``text`` as the marker ``name`` and return its path."""
    path = markers.path_for(name)
    path.write_text(text, encoding="utf-8")
    return path


def _directory(tmp_path: Path) -> MarkerDirectory:
    """Return a prepared marker directory under ``tmp_path``."""
    markers = _marker().MarkerDirectory(tmp_path / "markers")
    markers.prepare()
    return markers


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
        # The shim ends every record with a newline, so a cut one was never
        # completed and may have lost the compile that followed it.
        ("probe\ncomp", "unreported"),
        (f"probe\nprobe\ncompile {SERVER}", "unreported"),
        (f"probe\ncompile {IN_SCOPE}", "unreported"),
        ("probe\nprobe", "unreported"),
        ("probe", "unreported"),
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


def test_reading_a_marker_leaves_it_in_place(tmp_path: Path) -> None:
    """A read is a query: the file stays until something removes it."""
    markers = _directory(tmp_path)
    path = _written(markers, "4242-g7", "probe\nprobe\n")

    assert markers.read("4242-g7", SCOPE) == "probes_only", "the report is read"
    assert markers.read("4242-g7", SCOPE) == "probes_only", "and can be read again"
    assert path.exists(), "reading never removes the marker"


def test_removing_a_marker_deletes_it_and_tolerates_a_missing_one(
    tmp_path: Path,
) -> None:
    """Removal is its own explicit step, and repeating it is harmless."""
    markers = _directory(tmp_path)
    path = _written(markers, "4242-g7", "probe\n")

    markers.remove("4242-g7")
    markers.remove("4242-g7")

    assert not path.exists(), "the marker is gone"


def test_taking_a_marker_reads_it_once_and_removes_it(tmp_path: Path) -> None:
    """A marker is single-use, so the directory stays bounded by live groups."""
    markers = _directory(tmp_path)
    path = _written(markers, "4242-g7", "probe\nprobe\n")

    assert markers.take("4242-g7", SCOPE) == "probes_only", "the report is read"
    assert not path.exists(), "the marker was removed once taken"
    assert isinstance(markers.take("4242-g7", SCOPE), _marker().MarkerUnreadable), (
        "a second take finds nothing"
    )


def test_a_missing_marker_is_reported_as_unreadable_not_as_evidence(
    tmp_path: Path,
) -> None:
    """The reader says it could not read; mapping that to a label is not its job."""
    markers = _directory(tmp_path)

    unread = markers.read("4242-g8", SCOPE)

    assert isinstance(unread, _marker().MarkerUnreadable), unread
    assert isinstance(unread.error, FileNotFoundError), unread.error
    assert not list((tmp_path / "markers").iterdir()), "a read creates nothing"


def test_a_marker_that_is_a_symbolic_link_is_unreadable(tmp_path: Path) -> None:
    """A link is refused rather than followed, and reported as a read failure."""
    markers = _directory(tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("probe\nprobe\n", encoding="utf-8")
    markers.path_for("4242-g11").symlink_to(target)

    unread = markers.read("4242-g11", SCOPE)

    assert isinstance(unread, _marker().MarkerUnreadable), unread


def test_a_marker_is_read_only_up_to_its_bound(tmp_path: Path) -> None:
    """A runaway writer cannot make the supervisor read an unbounded file."""
    markers = _directory(tmp_path)
    path = _written(markers, "4242-g9", "probe\n" * 100_000)

    assert markers.take("4242-g9", SCOPE) == "unreported", (
        "a cut marker is incomplete evidence, never a hit"
    )
    assert not path.exists(), "an oversized marker is still removed"


def test_a_compile_beyond_the_bound_is_never_read_as_a_hit(tmp_path: Path) -> None:
    """Probes followed by a compile past the cut must not become ``probes_only``."""
    markers = _directory(tmp_path)
    _written(markers, "4242-g10", "probe\n" * 100_000 + f"compile {SCOPE}\n")

    assert markers.take("4242-g10", SCOPE) == "unreported", "the compile was cut off"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_marker_the_shim_could_not_have_written_is_never_a_hit(
    tmp_path: Path,
) -> None:
    """Probe lines in a read-only marker may have lost a compile record."""
    markers = _directory(tmp_path)
    path = _written(markers, "1-g1", "probe\nprobe\n")
    path.chmod(0o444)

    assert markers.read("1-g1", SCOPE) == "unreported", "refused, not a hit"

    path.chmod(0o644)
    assert markers.read("1-g1", SCOPE) == "probes_only", "a writable one is read"


def test_the_directory_is_private_and_sweeps_leftovers(tmp_path: Path) -> None:
    """Start-up removes markers an earlier process left behind."""
    markers = _directory(tmp_path)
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
    markers = _directory(tmp_path)

    with pytest.raises(ValueError, match="marker name"):
        markers.path_for("../outside")


def test_constructing_a_directory_touches_nothing_until_it_is_prepared(
    tmp_path: Path,
) -> None:
    """Construction is a query on names: no directory is made, no file removed."""
    root = tmp_path / "markers"
    root.mkdir()
    leftover = root / "1-g1"
    leftover.write_text("probe\n", encoding="utf-8")

    _marker().MarkerDirectory(root)
    absent = _marker().MarkerDirectory(tmp_path / "absent")

    assert leftover.exists(), "constructing never sweeps"
    assert not (tmp_path / "absent").exists(), "constructing never creates"
    absent.prepare()
    assert ((tmp_path / "absent").stat().st_mode & 0o777) == 0o700, "owner only"
