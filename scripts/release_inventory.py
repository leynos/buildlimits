"""Check the exact wheel and sdist payload before either is signed."""

from __future__ import annotations

import configparser
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

from scripts.release_assets import ReleaseAssetError, collect_distributions

_UNITS = frozenset({
    "buildlimits.slice",
    "buildlimits-compilers.slice",
    "buildlimits-supervisor.service",
    "buildlimits-sccache.service",
    "buildlimits-outcome-archive.service",
    "buildlimits-outcome-archive.timer",
    "supervisor.toml",
})


def _metadata(data: bytes, version: str) -> None:
    """Reject a renamed archive whose internal package identity differs.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    message = BytesParser().parsebytes(data)
    if message.get_all("Name") != ["buildlimits"] or message.get_all("Version") != [
        version
    ]:
        msg = "distribution metadata disagrees with buildlimits version"
        raise ReleaseAssetError(msg)


def _units(entries: list[str], prefix: str) -> None:
    """Require each provisioning file exactly once in either format.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    for name in _UNITS:
        if entries.count(f"{prefix}buildlimits/units/{name}") != 1:
            msg = f"missing or duplicate provisioning asset {name}"
            raise ReleaseAssetError(msg)


def qualify(directory: Path, manifest: Path) -> None:
    """Validate a release, for example qualify(Path('dist'), Path('pyproject.toml')).

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
    version = project["version"]
    stem = f"buildlimits-{version}"
    files = collect_distributions(directory)
    if [file.name for file in files] != [f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"]:
        msg = "unexpected buildlimits distribution inventory"
        raise ReleaseAssetError(msg)
    wheel, source = files
    with zipfile.ZipFile(wheel) as archive:
        _units(archive.namelist(), "")
        _metadata(archive.read(f"{stem}.dist-info/METADATA"), version)
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(archive.read(f"{stem}.dist-info/entry_points.txt").decode())
        installed = dict(config["console_scripts"])
        if installed != project["scripts"] or "build-limits-setup" not in installed:
            msg = "wheel console scripts disagree with expected installation"
            raise ReleaseAssetError(msg)
    with tarfile.open(source, "r:gz") as sdist:
        _units([member.name for member in sdist if member.isfile()], f"{stem}/")
        metadata = sdist.extractfile(f"{stem}/PKG-INFO")
        if metadata is None:
            msg = "missing sdist metadata"
            raise ReleaseAssetError(msg)
        _metadata(metadata.read(), version)


if __name__ == "__main__":
    qualify(Path("dist"), Path("pyproject.toml"))
