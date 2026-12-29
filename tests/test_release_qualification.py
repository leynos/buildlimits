"""Check the evidence required before files may enter the trusted publisher.

These tests supply local archives to release_qualification and invalid index
entries to release_assets. They enforce the build and staging checks in
release.yml without uploading distributions.
"""

import base64
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from scripts import (
    release_assets_cli,
    release_gh_version,
    release_qualification,
    release_version,
)
from scripts.release_assets import ReleaseAssetError
from scripts.release_files import collect_distributions
from scripts.release_metadata import parse_github_asset_digests, parse_pep691_index
from scripts.release_provenance import has_matching_subject

STEM = "buildlimits-1.0.0"
INDEX = "https://pypi.org/simple/buildlimits/"
METADATA = b"Name: buildlimits\nVersion: 1.0.0\n"


def _build_pair(directory: Path, fault: str) -> None:
    """Vary one archive property while preserving a readable pair."""
    units = sorted(Path("buildlimits/units").glob("*.*"))
    wheel_units = _units_for_archive(units, fault, "wheel unit", "supervisor.toml")
    source_units = _units_for_archive(units, fault, "source unit", "buildlimits.slice")
    with zipfile.ZipFile(directory / f"{STEM}-py3-none-any.whl", "w") as wheel:
        for unit in wheel_units:
            wheel.write(unit)
        wheel.writestr(
            f"{STEM}.dist-info/METADATA",
            METADATA.replace(b"1.0.0", b"1.0.1")
            if fault == "wheel version"
            else METADATA,
        )
        command = "wrong" if fault == "command" else "build-limits-setup"
        wheel.writestr(
            f"{STEM}.dist-info/entry_points.txt",
            f"[console_scripts]\n{command}=buildlimits.setup_cli:main\n",
        )
    _finish_wheel(directory / f"{STEM}-py3-none-any.whl", fault)
    with tarfile.open(directory / f"{STEM}.tar.gz", "w:gz") as source:
        for unit in source_units:
            source.add(unit, arcname=f"{STEM}/{unit}")
        metadata = b"Name: other\n" if fault == "source name" else METADATA
        info = tarfile.TarInfo(f"{STEM}/PKG-INFO")
        info.size = len(metadata)
        source.addfile(info, io.BytesIO(metadata))


def _finish_wheel(path: Path, fault: str) -> None:
    """Write Hatchling-style wheel headers and a self-indexed file manifest."""
    prefix = f"{STEM}.dist-info/"
    with zipfile.ZipFile(path, "a") as archive:
        if fault != "missing wheel":
            tag = "py3-none-win32" if fault == "wrong tag" else "py3-none-any"
            archive.writestr(
                prefix + "WHEEL",
                "Wheel-Version: 1.0\nGenerator: fixture\n"
                f"Root-Is-Purelib: true\nTag: {tag}\n",
            )
        if fault == "missing record":
            return
        rows = []
        for name in archive.namelist():
            data = archive.read(name)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            rows.append(f"{name},sha256={digest.decode().rstrip('=')},{len(data)}")
        if fault == "wrong digest":
            rows[0] = rows[0].replace("sha256=", "sha256=bad")
        if fault == "missing row":
            rows.pop()
        rows.append(f"{prefix}RECORD,,")
        archive.writestr(prefix + "RECORD", "\n".join(rows) + "\n")


def _units_for_archive(
    units: list[Path], fault: str, fault_name: str, missing_unit: str
) -> list[Path]:
    """Return archive units after applying one requested missing-file fault.

    For example, the wheel-unit fault omits “supervisor.toml” only from the
    wheel while the source archive retains its copy.
    """
    if fault != fault_name:
        return units
    return [unit for unit in units if unit.name != missing_unit]


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("valid", None),
        ("missing wheel", "WHEEL"),
        ("wrong tag", "WHEEL"),
        ("missing record", "RECORD"),
        ("missing row", "RECORD"),
        ("wrong digest", "RECORD"),
        ("source name", "metadata"),
        ("wheel version", "metadata"),
        ("command", "console scripts"),
        ("wheel unit", "provisioning"),
        ("source unit", "provisioning"),
        ("extra wheel", "inventory"),
    ],
)
def test_archive_qualification(tmp_path: Path, fault: str, error: str | None) -> None:
    """The sdist and wheel must independently support the standalone installation."""
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        '[project]\nversion="1.0.0"\n[project.scripts]\nbuild-limits-setup="buildlimits.setup_cli:main"\n',
        encoding="utf-8",
    )
    directory = tmp_path / "dist"
    directory.mkdir()
    _build_pair(directory, fault)
    if fault == "extra wheel":
        (directory / "other.whl").touch()
    if error is None:
        release_qualification.qualify_release(directory, manifest)
    else:
        with pytest.raises(ReleaseAssetError, match=error):
            release_qualification.qualify_release(directory, manifest)


@pytest.mark.parametrize(
    "names",
    [
        (),
        ("only.whl",),
        ("only.tar.gz",),
        ("unexpected.zip",),
        ("first.whl", "a.tar.gz", "b.tar.gz"),
    ],
)
def test_incomplete_or_ambiguous_build(tmp_path: Path, names: tuple[str, ...]) -> None:
    """An incomplete build cannot be passed to attestation."""
    for name in names:
        (tmp_path / name).touch()
    with pytest.raises(ReleaseAssetError):
        collect_distributions(tmp_path)


@pytest.mark.parametrize(
    ("version", "tag", "flag"),
    [
        ('"1.0.0"', "v1.0.0", "false"),
        ('"1.0.0rc1"', "v1.0.0rc1", "true"),
        ('"1.0.0"', "v1.0.1", None),
        ('"invalid"', "vinvalid", None),
        ("42", "v42", None),
        ('"1.0.0"', None, None),
    ],
)
def test_tag_gate_outputs(
    tmp_path: Path, version: str, tag: str | None, flag: str | None
) -> None:
    """Only matching public versions may supply downstream job outputs."""
    (tmp_path / "pyproject.toml").write_text(
        f"[project]\nversion={version}\n", encoding="utf-8"
    )
    outputs = tmp_path / "outputs"
    environment = {"GITHUB_OUTPUT": str(outputs)}
    if tag:
        environment["RELEASE_TAG"] = tag
    status = release_version.main(environment, tmp_path)
    if flag is None:
        assert status != 0 and not outputs.exists(), (
            "invalid release produced workflow outputs"
        )
    else:
        assert status == 0, "matching release tag refused"
        fields = dict(
            line.split("=", 1)
            for line in outputs.read_text(encoding="utf-8").splitlines()
        )
        assert fields == {"version": version.strip('"'), "prerelease": flag}, (
            "incorrect release classification"
        )


@pytest.mark.parametrize(
    ("line", "expected"),
    [("gh version 2.101.9", 1), ("unknown", 1), ("gh version 2.102.0", 0)],
)
def test_verifier_version_floor(line: str, expected: int) -> None:
    """Reject clients unable to enforce the provenance identity policy."""
    assert release_gh_version.main([line]) == expected, "incorrect verifier admission"


@pytest.mark.parametrize(
    "document",
    [
        "not JSON",
        "[]",
        "{}",
        '{"files":[null],"assets":[null]}',
        '{"files":[{}],"assets":[{}]}',
    ],
)
def test_invalid_destination_inventory(document: str) -> None:
    """Malformed responses cannot establish absence on either destination."""
    with pytest.raises(ReleaseAssetError):
        parse_pep691_index(document, INDEX)
    with pytest.raises(ReleaseAssetError):
        parse_github_asset_digests(document)


def test_duplicate_publication_records() -> None:
    """Even matching duplicate records leave a non-unique file identity."""
    name = "dist.whl"
    digest = "b" * 64
    file = {"filename": name, "url": name, "hashes": {"sha256": digest}}
    asset = {"name": name, "digest": "sha256:" + digest}
    with pytest.raises(ReleaseAssetError, match="repeats"):
        parse_pep691_index(json.dumps({"files": [file, file]}), INDEX)
    with pytest.raises(ReleaseAssetError, match="repeats"):
        parse_github_asset_digests(json.dumps({"assets": [asset, asset]}))


@pytest.mark.parametrize(
    "record",
    [
        None,
        [None],
        [{}],
        [{"verificationResult": {}}],
        [{"verificationResult": {"statement": {}}}],
        [{"verificationResult": {"statement": {"subject": [{"name": "dist.whl"}]}}}],
    ],
)
def test_missing_subject_evidence(record: object) -> None:
    """An incomplete verification result never establishes carry-over rights."""
    assert not has_matching_subject(record, "dist.whl", "a" * 64), (
        "accepted missing evidence"
    )


def test_collection_replaces_stale_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sign the downloaded pair without leftover files from an earlier attempt."""
    destination = tmp_path / "stage"
    destination.mkdir()
    (destination / "old.whl").touch()
    source = tmp_path / "download"
    source.mkdir()
    _build_pair(source, "valid")
    monkeypatch.setenv("SOURCE_DIR", str(source))
    monkeypatch.setenv("DIST_DIR", str(destination))
    release_assets_cli.app(["collect"], result_action="return_value")
    assert {file.name: file.read_bytes() for file in destination.iterdir()} == {
        file.name: file.read_bytes() for file in source.iterdir()
    }, "staging changed the signed file set"
