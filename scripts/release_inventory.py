"""Check the exact wheel and sdist payload before either is signed."""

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


def _qualify_wheel(
    wheel: Path, stem: str, version: str, scripts: dict[str, str]
) -> None:
    """Check wheel assets, metadata and installed command declarations.

    For example, a wheel missing a declared provisioning unit is rejected
    before its metadata can be used to authorize publication.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    with zipfile.ZipFile(wheel) as archive:
        _units(archive.namelist(), "")
        _metadata(archive.read(f"{stem}.dist-info/METADATA"), version)
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(archive.read(f"{stem}.dist-info/entry_points.txt").decode())
        installed = dict(config["console_scripts"])
        if installed != scripts or "build-limits-setup" not in installed:
            msg = "wheel console scripts disagree with expected installation"
            raise ReleaseAssetError(msg)


def _qualify_source(source: Path, stem: str, version: str) -> None:
    """Check source archive assets and package metadata.

    For example, an sdist with metadata for another project is refused even
    when its filename has the expected release version.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    with tarfile.open(source, "r:gz") as archive:
        _units([member.name for member in archive if member.isfile()], f"{stem}/")
        metadata = archive.extractfile(f"{stem}/PKG-INFO")
        if metadata is None:
            msg = "missing sdist metadata"
            raise ReleaseAssetError(msg)
        _metadata(metadata.read(), version)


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
    expected_names = [f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"]
    if [file.name for file in files] != expected_names:
        msg = "unexpected buildlimits distribution inventory"
        raise ReleaseAssetError(msg)
    wheel, source = files
    _qualify_wheel(wheel, stem, version, project["scripts"])
    _qualify_source(source, stem, version)


if __name__ == "__main__":
    qualify(Path("dist"), Path("pyproject.toml"))
