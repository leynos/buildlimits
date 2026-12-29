"""Protect the build and qualification contract of the composite action."""

from pathlib import Path

import yaml

ACTION = (
    Path(__file__).resolve().parents[1] / ".github/actions/pure-python-wheel/action.yml"
)


def test_release_action_qualifies_sdist_built_wheel_before_upload() -> None:
    """Build from the sdist and qualify both files before mandatory upload."""
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    steps = action["runs"]["steps"]
    build = next(step for step in steps if step.get("name") == "Build sdist and wheel")
    upload = next(
        step
        for step in steps
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    build_script = build["run"]
    sdist_build = build_script.index("uv build --sdist")
    wheel_build = build_script.index("uv build --wheel")
    command = (
        "uv run --locked --only-group release python -m scripts.release_qualification"
    )

    qualification = build_script.index(command)
    guide = ACTION.parents[3] / "docs/releasing.md"
    assert f"`{command}`" in guide.read_text(encoding="utf-8"), (
        "manual qualification must invoke the same archive validator as CI"
    )

    assert sdist_build < wheel_build, "the sdist must be built before its wheel"
    assert '"${sdists[0]}"' in build_script[wheel_build:], (
        "the wheel must be built from the generated source archive"
    )
    assert qualification > wheel_build, "qualify the completed archive pair"
    assert steps.index(upload) > steps.index(build), "qualify before upload"
    assert upload["with"]["if-no-files-found"] == "error", (
        "a missing release archive must fail the action"
    )
