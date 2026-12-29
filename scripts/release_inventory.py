"""Qualify the wheel and source archive before release attestation.

`qualify` checks the built pair's names, metadata, provisioning files, pure
wheel headers, RECORD entries, and declared console scripts. It reads local
archives and uses `release_assets.collect_distributions` and
`ReleaseAssetError`; the `pure-python-wheel` action runs it before uploading
the build artefact consumed by `release.yml`.
"""

import base64
import configparser
import csv
import hashlib
import io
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


def _wheel_headers(archive: zipfile.ZipFile, stem: str) -> None:
    """Check that the internal tag describes the advertised pure Python wheel.

    Raises
    ------
    ReleaseAssetError
        If mandatory wheel headers are absent or inconsistent.
    """
    name = f"{stem}.dist-info/WHEEL"
    if name not in archive.namelist():
        msg = "missing WHEEL metadata"
        raise ReleaseAssetError(msg)
    headers = BytesParser().parsebytes(archive.read(name))
    expected = {
        "Wheel-Version": "1.0",
        "Root-Is-Purelib": "true",
        "Tag": "py3-none-any",
    }
    if headers.defects or any(
        headers.get_all(key) != [value] for key, value in expected.items()
    ):
        msg = "WHEEL headers disagree with the pure Python release"
        raise ReleaseAssetError(msg)


def _wheel_record(archive: zipfile.ZipFile, stem: str) -> None:
    """Compare every archived file against the build backend's SHA-256 manifest.

    Raises
    ------
    ReleaseAssetError
        If RECORD omits, repeats or misrepresents a file.
    """
    record = f"{stem}.dist-info/RECORD"
    files = _record_members(archive, record)
    expected = [[record, "", ""]]
    expected.extend(_record_row(archive, name) for name in files)
    rows = _read_record(archive, record)
    if rows != sorted(expected):
        msg = "wheel RECORD differs from archive contents"
        raise ReleaseAssetError(msg)


def _record_members(archive: zipfile.ZipFile, record: str) -> set[str]:
    """Collect the files that require digest entries.

    Returns
    -------
    set[str]
        All members except directories and RECORD itself.

    Raises
    ------
    ReleaseAssetError
        If member names collide or the manifest is absent.
    """
    files = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
    if record not in files or len(files) != len(set(files)):
        msg = "missing RECORD or duplicate wheel member"
        raise ReleaseAssetError(msg)
    return set(files) - {record}


def _record_row(archive: zipfile.ZipFile, name: str) -> list[str]:
    """Reconstruct a manifest row from a wheel member.

    Returns
    -------
    list[str]
        Path, unpadded URL-safe SHA-256 and decimal byte length.
    """
    with archive.open(name) as stream:
        checksum = hashlib.sha256()
        while chunk := stream.read(65536):
            checksum.update(chunk)
        digest = checksum.digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return [name, f"sha256={encoded}", str(archive.getinfo(name).file_size)]


def _read_record(archive: zipfile.ZipFile, record: str) -> list[list[str]]:
    """Read the backend's UTF-8 manifest without discarding duplicate rows.

    Returns
    -------
    list[list[str]]
        Sorted CSV rows.

    Raises
    ------
    ReleaseAssetError
        If the manifest cannot be decoded.
    """
    try:
        with (
            archive.open(record) as raw,
            io.TextIOWrapper(raw, encoding="utf-8", newline="") as text,
        ):
            return sorted(csv.reader(text, strict=True))
    except (csv.Error, UnicodeError) as error:
        msg = "malformed wheel RECORD"
        raise ReleaseAssetError(msg) from error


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
        _wheel_headers(archive, stem)
        _wheel_record(archive, stem)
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
    """Validate the wheel and source archive against project release metadata.

    For example, ``dist`` must contain ``buildlimits-0.1.0-py3-none-any.whl``
    and ``buildlimits-0.1.0.tar.gz`` when the manifest declares version 0.1.0.
    Both archives are checked against the manifest and provisioning assets. An
    unexpected filename, missing asset or inconsistent metadata raises
    ``ReleaseAssetError``.

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.

    Examples
    --------
    With those archives present, call
    ``qualify(Path("dist"), Path("pyproject.toml"))``. Success returns None;
    mismatched metadata raises ReleaseAssetError before attestation.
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
