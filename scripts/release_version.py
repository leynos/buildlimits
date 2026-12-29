#!/usr/bin/env -S uv run python
# Python 3.14 is the minimum supported version declared by pyproject.toml.
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Check the project version against a release tag using only the stdlib.

The release.yml tag check reads pyproject.toml before building either
distribution. Keeping this check independent of the package lets the workflow
reject an inconsistent tag before installing build dependencies.
"""

import os
import re
import sys
import tomllib
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PRERELEASE_MARKER = re.compile(
    r"(?i)(?<=\d)[-_.]?(?:alpha|beta|preview|pre|rc|a|b|c|dev)(?:[-_.]?\d+)?(?=[+.-]|$)"
)


def is_prerelease(version: str) -> bool:
    """Return whether a PEP 440 version is a pre-release or development release.

    Local version labels do not affect the classification, and post-release
    labels alone remain final releases.

    Parameters
    ----------
    version : str
        A version string from ``[project].version``.

    Returns
    -------
    bool
        ``True`` for pre-release and development versions.

    Examples
    --------
    >>> is_prerelease("1.2.0rc1"), is_prerelease("1.2.0.post1")
    (True, False)
    >>> is_prerelease("1.2.0+dev.4")
    False
    """
    public_version = version.partition("+")[0]
    return _PRERELEASE_MARKER.search(public_version) is not None


def validate_tag_version(tag: str, version: str) -> None:
    """Require the release tag to equal ``v`` plus the declared version.

    Parameters
    ----------
    tag : str
        The complete tag name.
    version : str
        The version declared by ``pyproject.toml``.

    Raises
    ------
    ValueError
        If the tag is not an exact match.

    Examples
    --------
    >>> validate_tag_version("v1.2.0", "1.2.0")
    >>> validate_tag_version("1.2.0", "1.2.0")  # doctest: +IGNORE_EXCEPTION_DETAIL
    Traceback (most recent call last):
        ...
    ValueError
    """
    if not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc|\.dev|\.post)[0-9]+)?", version
    ):
        msg = "expected a canonical three-part public release version"
        raise ValueError(msg)
    expected = f"v{version}"
    if tag != expected:
        message = (
            f"Tag {tag!r} does not match pyproject.toml version {version!r}; "
            f"expected {expected!r}."
        )
        raise ValueError(message)


def _project_version(root: Path) -> str:
    """Read and validate ``[project].version`` from the manifest.

    Returns
    -------
    str

    Raises
    ------
    TypeError
        If the input violates the release contract.
    """
    document = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = document["project"]["version"]
    if not isinstance(version, str):
        msg = "pyproject.toml [project].version must be a string"
        raise TypeError(msg)
    return version


def main(
    environ: cabc.Mapping[str, str] | None = None, root: Path | None = None
) -> int:
    r"""Check the tag and append version outputs for the workflow.

    Parameters
    ----------
    environ : collections.abc.Mapping[str, str] or None
        Environment to read ``RELEASE_TAG`` and ``GITHUB_OUTPUT`` from. Use
        ``os.environ`` when ``None``.
    root : pathlib.Path or None
        Directory that holds ``pyproject.toml``. Use the current working
        directory when ``None``.

    Returns
    -------
    int
        ``0`` when the tag matches the version, otherwise ``1``.

    Examples
    --------
    >>> from pathlib import Path
    >>> from tempfile import TemporaryDirectory
    >>> with TemporaryDirectory() as directory:
    ...     root = Path(directory)
    ...     manifest = root / "pyproject.toml"
    ...     text = '[project]\nversion = "1.0.0"\n'
    ...     _ = manifest.write_text(text, encoding="utf-8")
    ...     output = root / "github-output"
    ...     main({"RELEASE_TAG": "v1.0.0", "GITHUB_OUTPUT": str(output)}, root)
    Release tag v1.0.0 matches pyproject.toml version 1.0.0.
    0
    """
    environment = os.environ if environ is None else environ
    project_root = Path.cwd() if root is None else root
    try:
        tag = environment["RELEASE_TAG"]
        output_path = Path(environment["GITHUB_OUTPUT"])
        version = _project_version(project_root)
        validate_tag_version(tag, version)
    except (KeyError, OSError, TypeError, ValueError) as error:
        match error:
            case KeyError(args=(key, *_)):
                message = f"required value {key!r} is missing"
            case KeyError():
                message = "a required value is missing"
            case _:
                message = str(error)
        print(
            f"::error file=pyproject.toml,title=Version check::{message}",
            file=sys.stderr,
        )
        return 1

    prerelease = str(is_prerelease(version)).lower()
    with output_path.open("a", encoding="utf-8") as output:
        output.write(f"version={version}\n")
        output.write(f"prerelease={prerelease}\n")
    print(f"Release tag {tag} matches pyproject.toml version {version}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
