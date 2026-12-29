"""Generated checks for verifier version, index polling, and provenance subjects."""

import json
import string

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scripts import release_gh_version
from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_index import IndexPolicy, poll_index
from scripts.release_provenance import has_matching_subject
from scripts.release_queries import read_inventory

_NAME = st.text(
    alphabet=string.ascii_lowercase + string.digits + "-_.", min_size=1, max_size=32
).map(lambda value: f"release-{value}.whl")
_DIGEST = st.text(alphabet=string.hexdigits, min_size=64, max_size=64)
_VERSION_PART = st.integers(min_value=0, max_value=999)


@given(major=_VERSION_PART, minor=_VERSION_PART, patch=_VERSION_PART)
def test_gh_version_floor_matches_lexicographic_version_order(
    major: int, minor: int, patch: int
) -> None:
    """The verifier admits precisely versions at or above its declared floor."""
    version = (major, minor, patch)
    line = f"gh version {major}.{minor}.{patch} (generated)"
    assert release_gh_version.main([line]) == (
        0 if version >= release_gh_version.MINIMUM_VERSION else 1
    ), "the command-line version check matches tuple ordering"


@st.composite
def _index_poll_cases(draw: st.DrawFn) -> tuple[list[int], list[str], list[str]]:
    """Generate an index response sequence and a subset of visible filenames."""
    statuses = draw(st.lists(st.sampled_from([200, 404, 500]), min_size=1, max_size=8))
    available = draw(st.lists(_NAME, min_size=1, max_size=5, unique=True))
    expected = draw(
        st.lists(st.sampled_from(available), max_size=len(available), unique=True)
    )
    return statuses, available, expected


@given(case=_index_poll_cases())
def test_index_poll_obeys_status_attempt_and_visibility_contract(
    case: tuple[list[int], list[str], list[str]],
) -> None:
    """Polling accepts visible names, bounds waits, and rejects other statuses."""
    statuses, names, expected = case
    digest = "a" * 64
    body = json.dumps({
        "files": [
            {
                "filename": name,
                "url": f"https://files.pythonhosted.org/{name}",
                "hashes": {"sha256": digest},
            }
            for name in names
        ]
    })
    fetched: list[int] = []
    sleeps: list[float] = []

    def fetch(_url: str) -> tuple[int, str]:
        """Record each poll and repeat the final status once responses run out."""
        status = statuses[min(len(fetched), len(statuses) - 1)]
        fetched.append(status)
        return status, body if status == 200 else ""

    policy = IndexPolicy(
        lambda url: read_inventory(url, fetch),
        sleeps.append,
        lambda: float(len(fetched)),
        len(statuses),
        0.25,
    )
    expected_index: dict[str, PypiFile] | None = None
    invalid_status: int | None = None
    for status in statuses:
        if status == 500:
            invalid_status = status
            break
        if status == 404:
            current: dict[str, PypiFile] = {}
        else:
            current = {
                name: PypiFile(digest, f"https://files.pythonhosted.org/{name}")
                for name in names
            }
        if not expected or set(expected) <= current.keys():
            expected_index = current
            break

    if invalid_status is not None:
        with pytest.raises(ReleaseAssetError, match="HTTP 500"):
            poll_index("https://pypi.org/simple/buildlimits/", expected, policy)
    elif expected_index is None:
        with pytest.raises(ReleaseAssetError, match="did not list"):
            poll_index("https://pypi.org/simple/buildlimits/", expected, policy)
    else:
        result = poll_index("https://pypi.org/simple/buildlimits/", expected, policy)
        assert set(result) == set(expected_index), (
            "poll returns the first satisfying index"
        )
        assert all(isinstance(item, PypiFile) for item in result.values()), (
            "index entries must be decoded"
        )
    assert len(sleeps) <= len(statuses) - 1, "polling sleeps only between attempts"
    assert len(fetched) <= len(statuses), (
        "polling respects the configured attempt budget"
    )


@given(name=_NAME, digest=_DIGEST, decoy_name=_NAME, decoy_digest=_DIGEST)
def test_provenance_subject_requires_exact_name_and_case_insensitive_digest(
    name: str, digest: str, decoy_name: str, decoy_digest: str
) -> None:
    """A matching subject survives decoys and digest letter-case changes."""
    upper_digest = digest.upper()
    document = [
        {
            "verificationResult": {
                "statement": {
                    "subject": [
                        {"name": decoy_name, "digest": {"sha256": decoy_digest}},
                        {"name": name, "digest": {"sha256": upper_digest}},
                    ]
                }
            }
        }
    ]
    assert has_matching_subject(document, name, digest), (
        "digest hex is case-insensitive"
    )
    assert not has_matching_subject(document, name + ".different", digest), (
        "a different asset name cannot inherit the proof"
    )
    different_digest = ("0" if digest[0].lower() != "0" else "1") + digest[1:]
    assert not has_matching_subject(document, name, different_digest), (
        "a different digest cannot inherit the proof"
    )
