"""Exercise the release workflow against isolated GitHub and PyPI state.

Hosts supplies the command boundary for release_assets_cli and release_recovery.
The simulated inventories let tests interrupt and resume draft reconciliation
without publishing files. The delivery guard tests reuse the same fixture.
"""

import hashlib
import json
from http import HTTPStatus
from pathlib import Path

import pytest
import yaml

from scripts import release_assets_cli as cli
from scripts import release_commands, release_version
from scripts.release_assets import ReleaseAssetError
from scripts.release_commands import Result
from scripts.release_metadata import parse_github_asset_digests, parse_pep691_index

WHEEL = "buildlimits-1.0.0-py3-none-any.whl"
SOURCE = "buildlimits-1.0.0.tar.gz"
PROOF = "10-1.sigstore.json"
PAIR = {WHEEL: b"wheel", SOURCE: b"sdist"}


def digest(data: bytes) -> str:
    """Return the digest carried in both fake inventories."""
    return hashlib.sha256(data).hexdigest()


SUCCESS = Result(0, "", "")


def drive(command: str) -> None:
    """Return control to the test after a successful Cyclopts command."""
    cli.app([command], result_action="return_value")


def recover() -> None:
    """Follow the workflow order, creating a draft before reconciling its bytes."""
    drive("ensure-draft")
    drive("recover-release")


class Hosts:
    """Simulate bounded command effects without credentials or network access."""

    def __init__(self) -> None:
        """Start before the first release."""
        self.assets: dict[str, bytes] = {}
        self.pypi: dict[str, bytes] = {}
        self.draft = False
        self.published = False
        self.delay = 0
        self.draft_lookup_delay = 0
        self.commands: list[list[str]] = []
        self.authorized = True
        self.uploads: list[str] = []
        self.edits: list[list[str]] = []
        self.github_downloads: dict[str, bytes] = {}
        self.pypi_downloads: dict[str, bytes] = {}
        self.index_result: Result | None = None

    def _index(self, destination: Path) -> Result:
        """Model pending project and delayed visibility."""
        if self.index_result is not None:
            return self.index_result
        if self.delay or not self.pypi:
            self.delay = max(0, self.delay - 1)
            destination.write_text("{}", encoding="utf-8")
            return Result(0, "404", "")
        files = [
            {
                "filename": name,
                "hashes": {"sha256": digest(data)},
                "url": f"https://files.pythonhosted.org/{name}",
            }
            for name, data in self.pypi.items()
        ]
        destination.write_text(json.dumps({"files": files}), encoding="utf-8")
        return Result(0, f"\n{HTTPStatus.OK.value}", "")

    def _verify(self, args: list[str]) -> Result:
        """Check that the simulated signed payload names this exact digest."""
        expected = {
            "--repo": "leynos/buildlimits",
            "--source-ref": "refs/tags/v1.0.0",
            "--source-digest": "f" * 40,
            "--signer-workflow": "leynos/buildlimits/.github/workflows/release.yml",
            "--predicate-type": "https://slsa.dev/provenance/v1",
            "--format": "json",
        }
        for flag, value in expected.items():
            assert flag in args, f"missing verification policy {flag}"
            assert args[args.index(flag) + 1] == value, f"incorrect value for {flag}"
        assert "--deny-self-hosted-runners" in args, "refuse self-hosted signatures"
        subjects = json.loads(
            Path(args[args.index("--bundle") + 1]).read_text(encoding="utf-8")
        )
        return Result(
            0,
            json.dumps([{"verificationResult": {"statement": {"subject": subjects}}}]),
            "",
        )

    def invoke(self, args: list[str], *, timeout: float = 150) -> Result:
        """Execute only the expected client operations."""
        assert timeout > 0, "client deadline must be positive"
        assert "--clobber" not in args, "immutable assets cannot be overwritten"
        self.commands.append(args.copy())
        match args:
            case ["curl", *rest] if "--write-out" in rest:
                return self._index(Path(rest[rest.index("--output") + 1]))
            case ["curl", *rest] if "--output" in rest:
                path = Path(rest[-2])
                path.write_bytes(
                    self.pypi_downloads.get(path.name, self.pypi[path.name])
                )
            case ["gh", "api" | "release", *_] if not self.authorized:
                return Result(1, "", "repository 404 authentication failed")
            case ["gh", "api", *_]:
                return self._inventory(args)
            case ["gh", "attestation", "verify", *_]:
                return self._verify(args)
            case ["gh", "release", op, *rest]:
                return self._release(op, rest)
            case _:
                pytest.fail(f"unexpected client {args}")
        return SUCCESS

    def _inventory(self, args: list[str]) -> Result:
        """Model complete authenticated inventories and delayed draft visibility."""
        assert args[-1] == "repos/leynos/buildlimits/releases?per_page=100", (
            "release discovery must bind its repository"
        )
        if self.draft_lookup_delay:
            self.draft_lookup_delay -= 1
            return Result(0, "[[]]", "")
        release = {"tag_name": "v1.0.0", "draft": not self.published}
        inventory = [[release]] if self.draft else [[]]
        return Result(0, json.dumps(inventory), "")

    def _release(self, op: str, args: list[str]) -> Result:
        """Expose create, download, upload and publish as separate effects."""
        if op == "view":
            if not self.draft:
                return Result(1, "", "release not found")
            assets = [
                {"name": name, "digest": "sha256:" + digest(data)}
                for name, data in self.assets.items()
            ]
            return Result(
                0, json.dumps({"assets": assets, "isDraft": not self.published}), ""
            )
        match op:
            case "create":
                assert args[args.index("--repo") + 1] == "leynos/buildlimits", (
                    "creation must use the same repository as discovery"
                )
                assert "--draft" in args, "release must begin private"
                self.draft = True
            case "upload" | "download":
                self._transfer_asset(op, Path(args[-1]))
            case "edit":
                assert "--draft=false" in args, "publication must un-draft"
                self.edits.append(args.copy())
                self.published = True
            case _:
                pytest.fail(f"unexpected operation {op}")
        return SUCCESS

    def _transfer_asset(self, operation: str, path: Path) -> None:
        """Transfer one named asset according to the simulated remote inventory."""
        if operation == "upload":
            assert path.name not in self.assets, "refusing duplicate upload"
            self.uploads.append(path.name)
            self.assets[path.name] = path.read_bytes()
        else:
            path.write_bytes(
                self.github_downloads.get(path.name, self.assets[path.name])
            )


def proof(files: dict[str, bytes]) -> bytes:
    """Build the fake verifier's fixture, never a production attestation."""
    return json.dumps([
        {"name": name, "digest": {"sha256": digest(data)}}
        for name, data in files.items()
    ]).encode()


@pytest.fixture
def hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hosts:
    """Wire the real release commands to isolated external effects."""
    work = tmp_path / "publication"
    work.mkdir()
    monkeypatch.chdir(work)
    for name, value in {
        "RELEASE_TAG": "v1.0.0",
        "GITHUB_REF": "refs/tags/v1.0.0",
        "GITHUB_SHA": "f" * 40,
        "GITHUB_REPOSITORY": "leynos/buildlimits",
        "DIST_DIR": "dist/release",
        "ATTESTATIONS_DIR": "dist/attestations",
        "STAGING_DIR": "stage",
        "PRERELEASE": "false",
        "GITHUB_OUTPUT": "outputs",
        "SIMPLE_INDEX_URL": "https://pypi.org/simple/buildlimits/",
    }.items():
        monkeypatch.setenv(name, value)
    service = Hosts()
    for module in (cli, release_commands):
        monkeypatch.setattr(module, "run_command", service.invoke)
    monkeypatch.setattr(cli, "_DRAFT_LOOKUP_DELAY_SECONDS", 0)
    monkeypatch.setattr(cli, "_INDEX_RETRY_DELAY_SECONDS", 0)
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
    drive("ensure-draft")
    drive("recover-release")
    assert hosts.uploads[0] == PROOF, "proof must precede files"
    drive("stage-pypi")
    outputs = Path("outputs").read_text(encoding="utf-8").splitlines()
    expected_upload = str(published.keys() != PAIR.keys()).lower()
    assert f"has-uploads={expected_upload}" in outputs, (
        "publisher gating follows missing names"
    )
    staged = {path.name: path.read_bytes() for path in Path("stage").iterdir()}
    assert staged.keys() == PAIR.keys() - published.keys(), "stage only missing files"
    hosts.pypi.update(staged)
    hosts.delay = 2
    drive("publish-release")
    assert hosts.published, "verified release stayed private"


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
    drive("ensure-draft")
    drive("recover-release")
    assert hosts.assets[WHEEL] == earlier[WHEEL], "preserve canonical bytes"
    assert "9-1.sigstore.json" not in hosts.uploads, "never replace older evidence"
    drive("stage-pypi")
    if origin == "github":
        assert Path("stage", WHEEL).read_bytes() == earlier[WHEEL], (
            "carry over the verified wheel"
        )


@pytest.mark.parametrize("cause", ["auth", "conflict", "unverified"])
def test_preflight_refuses_untrusted_bytes(hosts: Hosts, cause: str) -> None:
    """A conflicting release must stop before new uploads."""
    hosts.authorized = cause != "auth"
    hosts.pypi[WHEEL] = b"other"
    if cause == "conflict":
        hosts.assets[WHEEL] = b"unrelated"
    messages = {
        "auth": "gh release inventory failed",
        "conflict": "GitHub and PyPI disagree",
        "unverified": "no matching verified provenance",
    }
    with pytest.raises(ReleaseAssetError, match=messages[cause]):
        recover()
    assert not hosts.uploads, "refuse uploads on preflight failure"
    assert not hosts.published, "failed preflight must not publish"


@pytest.mark.parametrize("missing", [WHEEL, SOURCE, PROOF, "index"])
def test_refuse_incomplete_publication(hosts: Hosts, missing: str) -> None:
    """Final verification reads both inventories again."""
    drive("ensure-draft")
    drive("recover-release")
    if missing != "index":
        hosts.pypi.update(PAIR)
        del hosts.assets[missing]
    with pytest.raises(ReleaseAssetError):
        drive("publish-release")
    assert not hosts.published, "incomplete release must stay private"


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
    version = "1.2.3rc4"
    release_version.validate_tag_version(f"v{version}", version)
    assert release_version.is_prerelease(version), (
        "release candidate classified as final"
    )
    with pytest.raises(ValueError, match="expected"):
        release_version.validate_tag_version("v1.2.3", version)


def test_workflow_privilege_boundaries() -> None:
    """Only the protected publisher and signing job need identity tokens."""
    workflow = yaml.safe_load(
        Path(".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    assert workflow["concurrency"] == {
        "group": "release-${{ github.ref }}",
        "cancel-in-progress": False,
    }, "keep the active publication running and queue a same-tag retry"
    assert workflow["permissions"] == {}, "default token must have no grants"
    jobs = workflow["jobs"]
    assert {
        name
        for name, job in jobs.items()
        if job["permissions"].get("id-token") == "write"
    } == {"attest", "publish-pypi"}, "unexpected identity token grant"
    assert jobs["publish-pypi"]["environment"]["name"] == "pypi", (
        "publisher must use protected environment"
    )
    assert "draft-release" in jobs["publish-pypi"]["needs"], (
        "verify evidence before publishing"
    )
    assert "publish-pypi" in jobs["publish-release"]["needs"], (
        "confirm index upload before publishing"
    )


@pytest.mark.parametrize("public", [True, False])
def test_existing_release_guard(
    hosts: Hosts, public: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Never repair a public release or mutate a draft with foreign assets."""
    hosts.draft = True
    hosts.published = public
    if not public:
        hosts.assets["buildlimits-2.0.0.tar.gz"] = b"unexpected"
    original = hosts.assets.copy()
    drive("ensure-draft")
    with pytest.raises(ReleaseAssetError, match=r"draft|unexpected"):
        drive("recover-release")
    assert hosts.assets == original, "refusal must precede all uploads"
    assert "phase=recover-release outcome=failed" in capsys.readouterr().out, (
        "record refusal"
    )


@pytest.mark.parametrize(
    "extra", ["buildlimits-1.0.0-py3-none-linux_x86_64.whl", "buildlimits-2.0.0.tar.gz"]
)
def test_extra_asset_before_publication(
    hosts: Hosts, extra: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Check the final inventory even after successful staging."""
    drive("ensure-draft")
    drive("recover-release")
    hosts.pypi.update(PAIR)
    hosts.assets[extra] = b"foreign"
    with pytest.raises(ReleaseAssetError, match="unexpected"):
        drive("publish-release")
    assert not hosts.published, "a foreign distribution must block publication"
    output = capsys.readouterr().out
    assert "phase=recover-release outcome=success" in output, "record completion"
    assert "phase=publish-release outcome=failed" in output, "record refusal"
