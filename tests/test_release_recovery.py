"""Exercise the release workflow against isolated GitHub and PyPI state."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from scripts import release_assets_cli as cli
from scripts import release_commands, release_recovery, release_version
from scripts.release_assets import (
    ReleaseAssetError,
    parse_github_asset_digests,
    parse_pep691_index,
)
from scripts.release_commands import Result

WHEEL = "buildlimits-1.0.0-py3-none-any.whl"
SOURCE = "buildlimits-1.0.0.tar.gz"
PROOF = "10-1.sigstore.json"
PAIR = {WHEEL: b"wheel", SOURCE: b"sdist"}


def digest(data: bytes) -> str:
    """Return the digest carried in both fake inventories."""
    return hashlib.sha256(data).hexdigest()


class Hosts:
    """Simulate bounded command effects without credentials or network access."""

    def __init__(self) -> None:
        """Start before the first release."""
        self.assets: dict[str, bytes] = {}
        self.pypi: dict[str, bytes] = {}
        self.draft = False
        self.published = False
        self.delay = 0
        self.authorized = True
        self.uploads: list[str] = []

    def _index(self) -> Result:
        """Model pending project and delayed visibility."""
        if self.delay or not self.pypi:
            self.delay = max(0, self.delay - 1)
            return Result(0, "{}\n404", "")
        files = [
            {
                "filename": name,
                "hashes": {"sha256": digest(data)},
                "url": f"https://files.pythonhosted.org/{name}",
            }
            for name, data in self.pypi.items()
        ]
        return Result(0, json.dumps({"files": files}) + "\n200", "")

    def _verify(self, args: list[str]) -> Result:
        """Check that the simulated signed payload names this exact digest."""
        for flag in (
            "--source-ref",
            "--source-digest",
            "--signer-workflow",
            "--deny-self-hosted-runners",
        ):
            assert flag in args
        subjects = json.loads(Path(args[args.index("--bundle") + 1]).read_text())
        return Result(
            0,
            json.dumps([{"verificationResult": {"statement": {"subject": subjects}}}]),
            "",
        )

    def invoke(self, args: list[str], *, timeout: float = 150) -> Result:
        """Execute only the expected client operations."""
        assert timeout > 0
        assert "--clobber" not in args
        match args:
            case ["curl", *rest] if "--output" in rest:
                path = Path(rest[-2])
                path.write_bytes(self.pypi[path.name])
            case ["curl", *_]:
                return self._index()
            case ["gh", "attestation", "verify", *_]:
                return self._verify(args)
            case ["gh", "release", op, *rest]:
                return self._release(op, rest)
            case _:
                pytest.fail(f"unexpected client {args}")
        return Result(0, "", "")

    def _release(self, op: str, args: list[str]) -> Result:
        """Expose create, download, upload and publish as separate effects."""
        if not self.authorized:
            return Result(1, "", "authentication failed")
        if op == "view":
            if not self.draft:
                return Result(1, "", "release not found")
            assets = [
                {"name": name, "digest": "sha256:" + digest(data)}
                for name, data in self.assets.items()
            ]
            return Result(0, json.dumps({"assets": assets}), "")
        if op == "create":
            assert "--draft" in args
            self.draft = True
        elif op == "upload":
            path = Path(args[-1])
            assert path.name not in self.assets
            self.uploads.append(path.name)
            self.assets[path.name] = path.read_bytes()
        elif op == "download":
            path = Path(args[-1])
            path.write_bytes(self.assets[path.name])
        elif op == "edit":
            assert "--draft=false" in args
            self.published = True
        else:
            pytest.fail(f"unexpected operation {op}")
        return Result(0, "", "")


def proof(files: dict[str, bytes]) -> bytes:
    """Build the fake verifier's fixture, never a production attestation."""
    return json.dumps([
        {"name": name, "digest": {"sha256": digest(data)}}
        for name, data in files.items()
    ]).encode()


@pytest.fixture
def hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hosts:
    """Wire the real release commands to isolated external effects."""
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "RELEASE_TAG": "v1.0.0",
        "GITHUB_REF": "refs/tags/v1.0.0",
        "GITHUB_SHA": "f" * 40,
        "GITHUB_REPOSITORY": "leynos/buildlimits",
        "DIST_DIR": "dist/release",
        "STAGING_DIR": "stage",
        "PRERELEASE": "false",
        "GITHUB_OUTPUT": "outputs",
        "SIMPLE_INDEX_URL": "https://pypi.org/simple/buildlimits/",
    }.items():
        monkeypatch.setenv(name, value)
    service = Hosts()
    for module in (cli, release_commands, release_recovery):
        monkeypatch.setattr(module, "run_command", service.invoke)
    monkeypatch.setattr(cli.time, "sleep", lambda _delay: None)
    Path("dist/release").mkdir(parents=True)
    Path("dist/attestations").mkdir()
    for name, data in PAIR.items():
        Path("dist/release", name).write_bytes(data)
    Path("dist/attestations", PROOF).write_bytes(proof(PAIR))
    return service


@pytest.mark.parametrize("published", [{}, {WHEEL: b"wheel"}, PAIR])
def test_release_round_trip(hosts: Hosts, published: dict[str, bytes]) -> None:
    """Only missing names enter the protected publisher."""
    hosts.pypi.update(published)
    cli.app(["ensure-draft"], result_action="return_value")
    assert hosts.uploads[0] == PROOF
    cli.app(["stage-pypi"], result_action="return_value")
    staged = {path.name: path.read_bytes() for path in Path("stage").iterdir()}
    assert staged.keys() == PAIR.keys() - published.keys()
    hosts.pypi.update(staged)
    hosts.delay = 2
    cli.app(["publish-release"], result_action="return_value")
    assert hosts.published


@pytest.mark.parametrize("origin", ["github", "pypi", "both"])
def test_carry_over_verified_previous_bytes(hosts: Hosts, origin: str) -> None:
    """An interrupted attempt binds the old wheel to its own proof."""
    earlier = {WHEEL: b"older"}
    hosts.draft = True
    hosts.assets["9-1.sigstore.json"] = proof(earlier)
    if origin != "github":
        hosts.pypi.update(earlier)
    if origin != "pypi":
        hosts.assets.update(earlier)
    cli.app(["ensure-draft"], result_action="return_value")
    assert hosts.assets[WHEEL] == earlier[WHEEL]
    assert "9-1.sigstore.json" not in hosts.uploads
    cli.app(["stage-pypi"], result_action="return_value")
    if origin == "github":
        assert Path("stage", WHEEL).read_bytes() == earlier[WHEEL]


@pytest.mark.parametrize("cause", ["auth", "conflict", "unverified"])
def test_preflight_refuses_untrusted_bytes(hosts: Hosts, cause: str) -> None:
    """A conflicting release must stop before new uploads."""
    hosts.authorized = cause != "auth"
    hosts.pypi[WHEEL] = b"other"
    if cause == "conflict":
        hosts.assets[WHEEL] = b"unrelated"
    with pytest.raises(ReleaseAssetError):
        cli.app(["ensure-draft"], result_action="return_value")
    assert not hosts.uploads
    assert not hosts.published


@pytest.mark.parametrize("missing", [WHEEL, SOURCE, PROOF, "index"])
def test_refuse_incomplete_publication(hosts: Hosts, missing: str) -> None:
    """Final verification reads both inventories again."""
    cli.app(["ensure-draft"], result_action="return_value")
    if missing != "index":
        hosts.pypi.update(PAIR)
        del hosts.assets[missing]
    with pytest.raises(ReleaseAssetError):
        cli.app(["publish-release"], result_action="return_value")
    assert not hosts.published


@pytest.mark.parametrize(("name", "sha"), [("../file", "a" * 64), ("file", "bad")])
def test_reject_invalid_inventories(name: str, sha: str) -> None:
    """Neither origin can supply paths or malformed hashes."""
    with pytest.raises(ReleaseAssetError):
        parse_github_asset_digests(
            json.dumps({"assets": [{"name": name, "digest": "sha256:" + sha}]})
        )
    with pytest.raises(ReleaseAssetError):
        parse_pep691_index(
            json.dumps({
                "files": [
                    {
                        "filename": name,
                        "url": "https://example.org/file",
                        "hashes": {"sha256": sha},
                    }
                ]
            }),
            "https://pypi.org/",
        )


def test_prerelease_identity() -> None:
    """A prerelease tag must match the package exactly."""
    release_version.validate_tag_version("v1.2.3rc4", "1.2.3rc4")
    assert release_version.is_prerelease("1.2.3rc4")
    with pytest.raises(ValueError, match="expected"):
        release_version.validate_tag_version("v1.2.3", "1.2.3rc4")


def test_workflow_privilege_boundaries() -> None:
    """Only the protected publisher and signing job need identity tokens."""
    workflow = yaml.safe_load(Path(".github/workflows/release.yml").read_text())
    assert workflow["permissions"] == {}
    jobs = workflow["jobs"]
    assert {
        name
        for name, job in jobs.items()
        if job["permissions"].get("id-token") == "write"
    } == {"attest", "publish-pypi"}
    assert jobs["publish-pypi"]["environment"]["name"] == "pypi"
    assert "draft-release" in jobs["publish-pypi"]["needs"]
    assert "publish-pypi" in jobs["publish-release"]["needs"]
