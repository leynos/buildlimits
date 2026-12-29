"""Read wheel and source archive bytes into values for release policy.

ZIP, tar, email, CSV and entry-point decoding remain at this boundary. The
readers preserve member multiplicity and compute expected RECORD digests while
streaming file bytes. release_inventory validates these decoded values against
the package release rules without opening archives.
"""

import base64
import configparser
import csv
import dataclasses as dc
import hashlib
import io
import tarfile
import typing as typ
import zipfile
from email.parser import BytesParser

if typ.TYPE_CHECKING:
    from pathlib import Path

from scripts.release_assets import ReleaseAssetError


@dc.dataclass(frozen=True, slots=True)
class WheelValues:
    """Parsed wheel evidence, e.g. members include provisioning assets."""

    headers: dict[str, list[str]]
    expected_record: list[list[str]]
    record: list[list[str]]
    members: list[str]
    metadata: tuple[str, str]
    entry_points: dict[str, str]


@dc.dataclass(frozen=True, slots=True)
class SourceValues:
    """Parsed source evidence, e.g. metadata carries the declared version."""

    members: list[str]
    metadata: tuple[str, str]


def _metadata(data: bytes) -> tuple[str, str]:
    """Read package identity, e.g. PKG-INFO returns its name and version.

    Returns
    -------
    tuple[str, str]
        Package name and version.

    Raises
    ------
    ReleaseAssetError
        If either identity field is missing or repeated.
    """
    message = BytesParser().parsebytes(data)
    names = message.get_all("Name") or []
    versions = message.get_all("Version") or []
    if len(names) != 1 or len(versions) != 1:
        msg = "distribution metadata disagrees with buildlimits version"
        raise ReleaseAssetError(msg)
    return names[0], versions[0]


def _record_row(archive: zipfile.ZipFile, name: str) -> list[str]:
    """Hash one member, e.g. output includes its URL-safe SHA-256 digest.

    Returns
    -------
    list[str]
        Member path, digest and byte length.
    """
    with archive.open(name) as stream:
        checksum = hashlib.sha256()
        while chunk := stream.read(65536):
            checksum.update(chunk)
    encoded = base64.urlsafe_b64encode(checksum.digest()).rstrip(b"=").decode("ascii")
    return [name, f"sha256={encoded}", str(archive.getinfo(name).file_size)]


def _read_record(archive: zipfile.ZipFile, record: str) -> list[list[str]]:
    """Read CSV rows, e.g. malformed UTF-8 raises ReleaseAssetError.

    Returns
    -------
    list[list[str]]
        All parsed CSV rows, retaining duplicates.

    Raises
    ------
    ReleaseAssetError
        If the CSV or UTF-8 text is malformed.
    """
    try:
        with archive.open(record) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            return list(csv.reader(text, strict=True))
    except (csv.Error, UnicodeError) as error:
        msg = "malformed wheel RECORD"
        raise ReleaseAssetError(msg) from error


def _wheel_members(archive: zipfile.ZipFile, record_name: str) -> list[str]:
    """Collect wheel files, e.g. duplicate names are refused before hashing.

    Returns
    -------
    list[str]
        File names with their archive order preserved.

    Raises
    ------
    ReleaseAssetError
        If RECORD is missing or any file name is duplicated.
    """
    members = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
    if record_name not in members or len(members) != len(set(members)):
        msg = "missing RECORD or duplicate wheel member"
        raise ReleaseAssetError(msg)
    return members


def _expected_record(
    archive: zipfile.ZipFile, members: list[str], record_name: str
) -> list[list[str]]:
    """Calculate RECORD rows from wheel contents, leaving RECORD itself unhashed.

    Returns
    -------
    list[list[str]]
        Each row contains the path, digest and size, e.g. [record_name, "", ""].
    """
    rows = [[record_name, "", ""]]
    rows.extend(_record_row(archive, name) for name in set(members) - {record_name})
    return rows


def _console_scripts(data: bytes) -> dict[str, str]:
    """Decode entry points without expanding interpolation markers.

    Returns
    -------
    dict[str, str]
        Command names mapped to targets, e.g. {"tool": "package:main"}.
    """
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(data.decode())
    return dict(config["console_scripts"])


def read_wheel(path: Path, stem: str) -> WheelValues:
    """Read wheel evidence, e.g. its RECORD bytes determine expected hashes.

    Returns
    -------
    WheelValues
        Parsed headers, rows, members, metadata and command declarations.

    Raises
    ------
    ReleaseAssetError
        If members collide or RECORD is absent.
    """
    with zipfile.ZipFile(path) as archive:
        record_name = f"{stem}.dist-info/RECORD"
        members = _wheel_members(archive, record_name)
        record = _read_record(archive, record_name)
        expected = _expected_record(archive, members, record_name)
        header_name = f"{stem}.dist-info/WHEEL"
        entry_points_name = f"{stem}.dist-info/entry_points.txt"
        metadata_name = f"{stem}.dist-info/METADATA"
        if header_name not in members:
            msg = "missing WHEEL metadata"
            raise ReleaseAssetError(msg)
        if entry_points_name not in members or metadata_name not in members:
            msg = "missing wheel metadata"
            raise ReleaseAssetError(msg)
        headers = _headers(archive.read(header_name))
        return WheelValues(
            headers,
            expected,
            record,
            members,
            _metadata(archive.read(metadata_name)),
            _console_scripts(archive.read(entry_points_name)),
        )


def _headers(data: bytes) -> dict[str, list[str]]:
    """Parse WHEEL headers, e.g. each tag remains a separate value.

    Returns
    -------
    dict[str, list[str]]
        Selected header names and values.

    Raises
    ------
    ReleaseAssetError
        If headers are defective.
    """
    message = BytesParser().parsebytes(data)
    if message.defects:
        msg = "WHEEL headers disagree with the pure Python release"
        raise ReleaseAssetError(msg)
    return {
        key: message.get_all(key) or []
        for key in ("Wheel-Version", "Root-Is-Purelib", "Tag")
    }


def read_source(path: Path, stem: str) -> SourceValues:
    """Read source members, e.g. PKG-INFO returns package identity.

    Returns
    -------
    SourceValues
        Regular member names and package identity.

    Raises
    ------
    ReleaseAssetError
        If package metadata is absent.
    """
    with tarfile.open(path, "r:gz") as archive:
        members = [member.name for member in archive if member.isfile()]
        metadata = archive.extractfile(f"{stem}/PKG-INFO")
        if metadata is None:
            msg = "missing sdist metadata"
            raise ReleaseAssetError(msg)
        return SourceValues(members, _metadata(metadata.read()))
