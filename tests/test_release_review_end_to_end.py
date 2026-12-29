"""Exercise the installed setup command and isolated release refusal path."""

import os
import shutil
import subprocess as sp
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(
    command: list[str], *, cwd: Path, env: dict[str, str]
) -> sp.CompletedProcess[str]:
    """Run one bounded test process and retain its diagnostics."""
    return sp.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


def _run_qualification(directory: Path, manifest: Path) -> sp.CompletedProcess[str]:
    """Run the release adapter, e.g. return zero for a qualified archive pair.

    Examples
    --------
    `_run_qualification(dist, ROOT / "pyproject.toml")` returns the adapter's
    status and diagnostics for the actual files in `dist`.
    """
    return _run(
        [
            sys.executable,
            "-m",
            "scripts.release_qualification",
            "--directory",
            str(directory),
            "--manifest",
            str(manifest),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def _build_archive_pair(uv: str, directory: Path) -> tuple[Path, ...]:
    """Build the sdist and its wheel.

    Examples
    --------
    `_build_archive_pair(uv, work / "dist")` returns exactly one sdist and the
    wheel built from that source archive.
    """
    build_sdist = _run(
        [
            uv,
            "build",
            "--sdist",
            "--no-sources",
            "--no-create-gitignore",
            "--out-dir",
            str(directory),
        ],
        cwd=ROOT,
        env=os.environ.copy(),
    )
    assert build_sdist.returncode == 0, (
        build_sdist.stdout,
        build_sdist.stderr,
    )
    sdists = list(directory.glob("*.tar.gz"))
    assert len(sdists) == 1 and not list(directory.glob("*.whl")), (
        "build exactly one source archive before the wheel"
    )
    build_wheel = _run(
        [
            uv,
            "build",
            "--wheel",
            "--no-sources",
            "--no-create-gitignore",
            "--out-dir",
            str(directory),
            str(sdists[0]),
        ],
        cwd=ROOT,
        env=os.environ.copy(),
    )
    assert build_wheel.returncode == 0, (build_wheel.stdout, build_wheel.stderr)
    archives = tuple(sorted([*directory.glob("*.whl"), *directory.glob("*.tar.gz")]))
    assert len(archives) == 2, "build one wheel from the source archive"
    return archives


def _alter_record(wheel: Path, destination: Path) -> Path:
    """Change one wheel digest.

    Examples
    --------
    `_alter_record(wheel, altered_path)` returns the copied archive with a
    RECORD row whose digest no longer matches the member bytes.
    """
    with zipfile.ZipFile(wheel) as archive:
        entries = {
            info.filename: archive.read(info.filename) for info in archive.infolist()
        }
    record_name = next(name for name in entries if name.endswith(".dist-info/RECORD"))
    record_rows = entries[record_name].decode("utf-8").splitlines()
    record_rows[0] = record_rows[0].replace("sha256=", "sha256=bad", 1)
    entries[record_name] = ("\n".join(record_rows) + "\n").encode("utf-8")
    with zipfile.ZipFile(destination, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return destination


def _require_record_refusal(wheel: Path, source: Path, work: Path) -> None:
    """Require qualification to refuse a changed digest.

    Examples
    --------
    `_require_record_refusal(wheel, sdist, work)` returns only after tampered
    RECORD bytes fail qualification with a RECORD diagnostic.
    """
    altered_pair = work / "altered-pair"
    altered_pair.mkdir()
    shutil.copy2(source, altered_pair / source.name)
    _alter_record(wheel, altered_pair / wheel.name)
    refused = _run_qualification(altered_pair, ROOT / "pyproject.toml")
    assert refused.returncode != 0, "altered wheel RECORD must fail qualification"
    assert "RECORD" in refused.stderr, "report the archive integrity failure"


def _install_and_render_archives(
    uv: str, archives: tuple[Path, ...], work: Path
) -> list[str]:
    """Install each built file and return its rendered output.

    Examples
    --------
    `_install_and_render_archives(uv, pair, work)` returns one output per
    archive after both standalone installs render successfully.
    """
    rendered: list[str] = []
    for number, archive in enumerate(archives):
        environment = work / f"environment-{number}"
        create = _run(
            [uv, "venv", "--python", "3.14", str(environment)],
            cwd=work,
            env=os.environ.copy(),
        )
        assert create.returncode == 0, (create.stdout, create.stderr)
        python = environment / "bin/python"
        install = _run(
            [uv, "pip", "install", "--python", str(python), str(archive)],
            cwd=work,
            env=os.environ.copy(),
        )
        assert install.returncode == 0, (archive.name, install.stdout, install.stderr)
        result = _run(
            [
                str(environment / "bin/build-limits-setup"),
                "--render",
                "--sccache",
                "--history",
            ],
            cwd=work,
            env={**os.environ, "PYTHONPATH": "", "PATH": str(work)},
        )
        assert result.returncode == 0, (archive.name, result.stdout, result.stderr)
        rendered.append(result.stdout.replace(str(environment), "<environment>"))
    return rendered


def test_built_archives_install_and_render_seven_units(tmp_path: Path) -> None:
    """The wheel and sdist render identical units from outside the checkout."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("release qualification needs uv")
    interpreter = _run([uv, "python", "find", "3.14"], cwd=ROOT, env=os.environ.copy())
    if interpreter.returncode:
        pytest.skip("release qualification needs Python 3.14")

    work = tmp_path.resolve(strict=True)
    # Rendering needs an executable path but never starts the cache server.
    (work / "sccache").symlink_to(sys.executable)
    archives = _build_archive_pair(uv, work / "artefacts")
    manifest = ROOT / "pyproject.toml"
    qualified = _run_qualification(work / "artefacts", manifest)
    assert qualified.returncode == 0, (qualified.stdout, qualified.stderr)
    wheel = next(path for path in archives if path.name.endswith(".whl"))
    source = next(path for path in archives if path.name.endswith(".tar.gz"))
    _require_record_refusal(wheel, source, work)

    rendered = _install_and_render_archives(uv, archives, work)
    expected = (
        "buildlimits-compilers.slice",
        "buildlimits.slice",
        "buildlimits-supervisor.service",
        "buildlimits-sccache.service",
        "buildlimits-outcome-archive.service",
        "buildlimits-outcome-archive.timer",
        "supervisor.toml",
    )
    assert all(name in rendered[0] for name in expected), (
        "render every provisioning asset"
    )
    assert rendered[0] == rendered[1], "wheel and source archive render matching units"


def test_release_cli_reports_fake_client_refusal(tmp_path: Path) -> None:
    """The CLI records a failed phase and refusal using fake clients only."""
    work = tmp_path.resolve(strict=True)
    binaries = work / "bin"
    binaries.mkdir()
    marker = work / "gh-called"
    curl = binaries / "curl"
    curl.write_text("#!/bin/sh\nexit 22\n", encoding="utf-8")
    curl.chmod(0o755)
    gh = binaries / "gh"
    gh.write_text(f"#!/bin/sh\nprintf called > {marker}\nexit 0\n", encoding="utf-8")
    gh.chmod(0o755)
    distributions = work / "release"
    distributions.mkdir()
    (distributions / "buildlimits-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
    (distributions / "buildlimits-1.0.0.tar.gz").write_bytes(b"source")
    env = {
        **os.environ,
        "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
        "PYTHONPATH": str(ROOT),
        "DIST_DIR": str(distributions),
        "SIMPLE_INDEX_URL": "https://pypi.invalid/simple/buildlimits/",
        "RELEASE_TAG": "v1.0.0",
        "GITHUB_REPOSITORY": "leynos/buildlimits",
        "GITHUB_REF": "refs/tags/v1.0.0",
        "GITHUB_SHA": "f" * 40,
        "PROOFS_PATH": str(work / "proofs.json"),
        "ATTESTATIONS_DIR": str(work / "attestations"),
    }
    result = _run(
        [sys.executable, "-m", "scripts.release_assets_cli", "stage-pypi"],
        cwd=work,
        env=env,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, "a failed curl must refuse staging"
    assert "phase=stage-pypi outcome=failed" in output, "record the failed phase"
    assert "curl Simple index request failed with exit 22" in output, (
        "report a bounded refusal"
    )
    assert not marker.exists(), "the failed PyPI query never calls GitHub"
    assert not (work / "proofs.json").exists(), "refusal writes no proof selection"
