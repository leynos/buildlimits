"""Exercise the installed setup command and isolated release refusal path."""

import os
import shutil
import subprocess as sp
import sys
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
    artefacts = work / "artefacts"
    build = _run(
        [uv, "build", "--no-sources", "--out-dir", str(artefacts)],
        cwd=ROOT,
        env=os.environ.copy(),
    )
    assert build.returncode == 0, (build.stdout, build.stderr)
    archives = sorted([*artefacts.glob("*.whl"), *artefacts.glob("*.tar.gz")])
    assert len(archives) == 2, "build one wheel and one source archive"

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
