"""Exercise workflow refusal, escaping and production draft retry wiring."""

import os
import runpy
import sys
import typing as typ
from contextlib import nullcontext
from unittest import mock

import pytest
from cyclopts import App
from test_release_recovery import hosts as hosts

from scripts import release_assets_cli as cli
from scripts.release_assets import ReleaseAssetError
from scripts.release_assets_cli import (
    _DRAFT_LOOKUP_DELAY_SECONDS as PRODUCTION_DRAFT_DELAY,
)
from scripts.release_digests import require_matching_digests

if typ.TYPE_CHECKING:
    from test_release_recovery import Hosts


def test_main_escapes_workflow_command_data(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Untrusted errors cannot create a second workflow command."""
    failure_text = ValueError("100%\r\n::warning::injected")
    monkeypatch.setattr(App, "__call__", mock.Mock(side_effect=failure_text))
    monkeypatch.delitem(sys.modules, "scripts.release_assets_cli")
    with pytest.raises(SystemExit) as failure:
        runpy.run_module("scripts.release_assets_cli", run_name="__main__")
    assert failure.value.code == 1, "workflow refusal must fail the process"
    assert capsys.readouterr().err == "::error::100%25%0D%0A::warning::injected\n", (
        "escape percent and line controls inside exactly one workflow error"
    )


@pytest.mark.parametrize("name", ["DIST_DIR", "RELEASE_TAG"])
@pytest.mark.parametrize("value", [None, "", " "])
def test_required_workflow_values_are_validated(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str | None
) -> None:
    """Absent and blank composition inputs fail with their exact identity."""
    monkeypatch.setitem(os.environ, "SOURCE_DIR", ".")
    if value is None:
        monkeypatch.delitem(os.environ, name, raising=False)
    else:
        monkeypatch.setitem(os.environ, name, value)
    action = cli._collect if name == "DIST_DIR" else cli._ensure_draft
    with pytest.raises(
        ReleaseAssetError, match=f"required environment variable {name} is missing"
    ):
        action()


def test_cli_exhausts_production_draft_budget_before_creation(
    hosts: Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three absent inventories precede creation with two two-second pauses."""
    monkeypatch.setattr(cli, "_DRAFT_LOOKUP_DELAY_SECONDS", PRODUCTION_DRAFT_DELAY)
    hosts.draft_lookup_delay = 3
    sleeps: list[float] = []
    cli._ensure_draft(sleep=sleeps.append)
    assert [cmd[:3] for cmd in hosts.commands] == [["gh", "api", "--method"]] * 3 + [
        ["gh", "release", "create"]
    ], "production lookup budget and write ordering must remain explicit"
    assert sleeps == [2, 2], "production pauses occur only between the three reads"


@pytest.mark.parametrize("actual", ["a", "b", None])
def test_draft_digest_policy_compares_values(actual: str | None) -> None:
    """Missing and changed advertised identities refuse verified local bytes."""
    outcome = (
        nullcontext()
        if actual == "a"
        else pytest.raises(ReleaseAssetError, match="GitHub draft differs")
    )
    with outcome:
        require_matching_digests({"wheel.whl": "a"}, {"wheel.whl": actual})
