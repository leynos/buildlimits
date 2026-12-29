"""Exercise recovery ordering with an adapter that never accesses the host."""

from pathlib import Path
from unittest import mock

import pytest

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_ports import ProvenancePolicy, ReleaseOperations
from scripts.release_recovery import execute_recovery, plan_recovery


def _memory_release() -> mock.Mock:
    """Supply one current proof and refuse unexpected filesystem operations.

    Returns
    -------
    mock.Mock
        A release port whose upload calls retain their order.
    """
    adapter = mock.create_autospec(ReleaseOperations, instance=True, spec_set=True)
    adapter.bundles.return_value = [Path("uncreated/10-1.sigstore.json")]
    adapter.verify.return_value = True
    adapter.digest.return_value = "a" * 64
    adapter.download.side_effect = AssertionError("unexpected download")
    adapter.remove.side_effect = AssertionError("unexpected replacement")
    adapter.restore_pypi.side_effect = AssertionError("unexpected PyPI download")
    return adapter


@pytest.mark.parametrize("existing", [False, True])
def test_recovery_uploads_only_missing_files(existing: bool) -> None:
    """First publication sends proof first and a partial retry preserves its wheel."""
    wheel = Path("absent.whl")
    assets: dict[str, str | None] = {wheel.name: "a" * 64} if existing else {}
    plan = plan_recovery("v1", (wheel,), {}, assets)
    adapter = _memory_release()
    selected = execute_recovery(
        plan,
        ProvenancePolicy(
            "owner/repo", "refs/tags/v1", "f" * 40, "workflow", "predicate"
        ),
        adapter=adapter,
        directory=Path("uncreated"),
    )
    assert selected == {"10-1.sigstore.json": "a" * 64}, (
        "only the selected proof is recorded"
    )
    assert [call.args[1].name for call in adapter.upload.call_args_list] == [
        "10-1.sigstore.json",
        *([] if existing else [wheel.name]),
    ], "upload the proof and only missing distributions"


def test_conflicting_inventories_refuse_before_any_upload() -> None:
    """Policy rejects inconsistent remote identities before invoking a writer."""
    wheel = Path("absent.whl")
    plan = plan_recovery(
        "v1",
        (wheel,),
        {wheel.name: PypiFile("a" * 64, "https://example.org/wheel")},
        {wheel.name: "b" * 64},
    )
    adapter = _memory_release()
    with pytest.raises(ReleaseAssetError, match="disagree"):
        execute_recovery(
            plan,
            ProvenancePolicy(
                "owner/repo", "refs/tags/v1", "f" * 40, "workflow", "predicate"
            ),
            adapter=adapter,
            directory=Path("uncreated"),
        )
    adapter.upload.assert_not_called()
