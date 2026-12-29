"""Generate release-origin and digest combinations through pure policies."""

import string
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_digests import require_matching_digests
from scripts.release_recovery import plan_recovery, require_bundles

_DISTRIBUTION = "buildlimits-1.0.0.tar.gz"
_BUNDLE = "42-7.sigstore.json"
_SHA256 = st.text(alphabet=string.hexdigits, min_size=64, max_size=64).map(str.lower)
_ORIGINS = st.sampled_from(("local", "github", "pypi", "both"))


class _RecoveryScenario(typ.NamedTuple):
    """One generated inventory origin and the digest from each byte source."""

    origin: str
    pypi_digest: str
    github_digest: str
    local_digest: str


@st.composite
def _recovery_scenarios(draw: st.DrawFn) -> _RecoveryScenario:
    """Draw one origin together with valid source digests for reconciliation.

    Returns
    -------
    _RecoveryScenario
        For example, a ``both`` scenario contains independent PyPI, GitHub and
        local digests so the pure planner's source precedence can be exercised.
    """
    return _RecoveryScenario(
        draw(_ORIGINS),
        draw(_SHA256),
        draw(_SHA256),
        draw(_SHA256),
    )


def _candidate_digest(expected: str, mode: str) -> str | None:
    """Return a matching, distinct, or absent candidate digest for a policy case.

    Returns
    -------
    str or None
        For example, ``_candidate_digest("a" * 64, "different")`` returns a
        valid SHA-256-shaped value that cannot equal the expected digest.
    """
    match mode:
        case "matching":
            return expected
        case "different":
            replacement = "0" if expected[0] != "0" else "1"
            return f"{replacement}{expected[1:]}"
        case "missing":
            return None
        case _:
            raise AssertionError(f"unknown candidate digest mode: {mode}")


@pytest.mark.parametrize("release_mode", ["matching", "different", "missing"])
@pytest.mark.parametrize("bundle_mode", ["matching", "different", "missing"])
@given(scenario=_recovery_scenarios())
def test_generated_origins_reconcile_only_matching_release_bytes(
    scenario: _RecoveryScenario,
    release_mode: str,
    bundle_mode: str,
) -> None:
    """The selected origin supplies the digest required at final readback."""
    origin = scenario.origin
    has_pypi = origin in {"pypi", "both"}
    has_github = origin in {"github", "both"}
    index = (
        {
            _DISTRIBUTION: PypiFile(
                scenario.pypi_digest, "https://files.pythonhosted.org/buildlimits"
            )
        }
        if has_pypi
        else {}
    )
    draft_assets: dict[str, str | None] = (
        {_DISTRIBUTION: scenario.github_digest} if has_github else {}
    )

    plan = plan_recovery("v1.0.0", (_DISTRIBUTION,), index, draft_assets)

    expected_source = "PyPI" if has_pypi else "GitHub" if has_github else "local"
    expected_digest = (
        scenario.pypi_digest
        if has_pypi
        else scenario.github_digest
        if has_github
        else scenario.local_digest
    )
    assert plan.sources == {_DISTRIBUTION: expected_source}, (
        "PyPI wins first, then an existing GitHub copy, then the local build"
    )

    expected_distribution = {_DISTRIBUTION: expected_digest}
    release_digest = _candidate_digest(expected_digest, release_mode)
    actual_release = {_DISTRIBUTION: release_digest}
    if release_mode == "matching":
        require_matching_digests(expected_distribution, actual_release)
    else:
        with pytest.raises(ReleaseAssetError, match="GitHub draft differs"):
            require_matching_digests(expected_distribution, actual_release)

    expected_bundle = {_BUNDLE: expected_digest}
    bundle_digest = _candidate_digest(expected_digest, bundle_mode)
    actual_bundle = {_BUNDLE: bundle_digest}
    if bundle_mode == "matching":
        require_bundles(expected_bundle, actual_bundle)
    else:
        with pytest.raises(
            ReleaseAssetError, match="verified provenance missing or changed"
        ):
            require_bundles(expected_bundle, actual_bundle)
