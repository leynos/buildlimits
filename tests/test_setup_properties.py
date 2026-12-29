"""Standalone rendering and publication invariants across input ranges.

These tests exercise the setup adapter without a user manager. Every generated
installation starts in a fresh directory, like a retry after an interruption.
"""

import json
import shlex
import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import setup_cli, setup_install, setup_options, setup_render


@given(st.text(alphabet=st.characters(categories=("L", "N", "P", "Zs", "S"))))
def test_systemd_argument_round_trip(text: str) -> None:
    """Every accepted argument survives quoting and specifier expansion."""
    path = Path("/tool") / f'a %h "{text}"'
    if "$" in str(path) or not str(path).isprintable():
        with pytest.raises(setup_cli.SetupError):
            setup_render.argument(path)
        return
    word = setup_render.argument(path)
    assert word.count("%") == 2 * str(path).count("%"), "escape every specifier"
    assert len(shlex.split(word)) == 1, "quote as one systemd word"
    assert json.loads(word.replace("%%", "%")) == str(path), "preserve the path"


@given(st.sampled_from(["$", "\n", "\x00", "\t", "\r"]), st.text())
def test_unsafe_argument_is_rejected(character: str, suffix: str) -> None:
    """A control or dollar character anywhere in the path is refused."""
    with pytest.raises(setup_cli.SetupError):
        setup_render.argument(Path("/bin/command" + character + suffix))


@given(st.sets(st.integers(min_value=0, max_value=3)))
def test_partial_install_converges(present: set[int]) -> None:
    """Complete every subset of an installation and retain all surviving inodes."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        units = root / "systemd/user"
        units.mkdir(parents=True)
        files = {
            root / "supervisor.toml": "slots = 2",
            units / "buildlimits.slice": "slice",
            units / "buildlimits-compilers.slice": "child",
            units / "buildlimits-supervisor.service": "service",
        }
        original = {}
        for index, (path, content) in enumerate(files.items()):
            if index in present:
                path.write_text(content)
                original[path] = path.stat().st_ino
        setup_install.install(units, files)
        installed = {path: path.stat().st_ino for path in files}
        assert original.items() <= installed.items(), "keep surviving files"
        setup_install.install(units, files)
        assert installed == {path: path.stat().st_ino for path in files}, "no rewrites"
        assert files == {path: path.read_text() for path in files}, "preserve contents"


@given(
    parts=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1),
        min_size=1,
        max_size=5,
    ),
    absolute=st.booleans(),
)
def test_configuration_root_preserves_absolute_paths_and_refuses_relative_ones(
    parts: list[str], *, absolute: bool
) -> None:
    """Generated XDG paths cannot silently become relative installation roots."""
    path = Path(*parts)
    if absolute:
        path = Path("/") / path
        assert setup_options.config_root({"XDG_CONFIG_HOME": str(path)}) == path, (
            "preserve the explicit absolute configuration root"
        )
    else:
        with pytest.raises(setup_cli.SetupError, match="absolute"):
            setup_options.config_root({"XDG_CONFIG_HOME": str(path)})
