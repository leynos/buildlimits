"""Generated invariants for release version and asset validation.

Hypothesis supplies varied inputs to the release helpers so inventory and
version checks can be verified without invoking the publication workflow.
"""

import json
import string

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scripts import release_version
from scripts.release_assets import PypiFile, ReleaseAssetError, missing_names
from scripts.release_digests import digest_mismatches
from scripts.release_metadata import parse_github_asset_digests, parse_pep691_index

_SAFE_CHARACTERS = string.ascii_letters + string.digits + "._+-"
_SAFE_NAME = st.text(alphabet=_SAFE_CHARACTERS, max_size=24).map(
    lambda suffix: f"artefact{suffix}"
)
_BASE_VERSION = st.tuples(
    st.integers(min_value=0, max_value=9999),
    st.integers(min_value=0, max_value=9999),
    st.integers(min_value=0, max_value=9999),
).map(lambda parts: f"{parts[0]}.{parts[1]}.{parts[2]}")
_VERSION_SUFFIX = st.one_of(
    st.just(""),
    st.tuples(
        st.sampled_from(("a", "b", "rc", ".dev", ".post")),
        st.integers(min_value=0, max_value=9999),
    ).map(lambda suffix: f"{suffix[0]}{suffix[1]}"),
)
_VERSION = st.tuples(_BASE_VERSION, _VERSION_SUFFIX).map("".join)
_LOCAL_LABEL = st.lists(
    st.text(alphabet=string.ascii_lowercase + string.digits, min_size=1, max_size=8),
    min_size=1,
    max_size=4,
).map(".".join)
_SHA256 = st.text(alphabet=string.hexdigits, min_size=64, max_size=64).map(str.lower)
_INVALID_SHA256 = st.one_of(
    st.text(alphabet=string.hexdigits, max_size=63),
    st.text(alphabet=string.hexdigits, min_size=65, max_size=80),
    st.tuples(_SHA256, st.sampled_from(("g", "z", ":"))).map(
        lambda value: f"{value[0][:-1]}{value[1]}{value[0][-1]}"
    ),
)
_INVALID_NAME = st.one_of(
    _SAFE_NAME.map(lambda leaf: f"../{leaf}"),
    st.tuples(_SAFE_NAME, _SAFE_NAME).map(lambda pair: f"{pair[0]}/{pair[1]}"),
    st.tuples(_SAFE_NAME, _SAFE_NAME).map(lambda pair: f"{pair[0]}\\{pair[1]}"),
    st.tuples(_SAFE_NAME, st.sampled_from((" ", ":", "?", "é"))).map(
        lambda pair: f"{pair[0]}{pair[1]}"
    ),
)


@given(version=_VERSION, local_label=_LOCAL_LABEL)
def test_local_labels_do_not_change_prerelease_classification(
    version: str, local_label: str
) -> None:
    """A PEP 440 local label does not change the public version's stage."""
    assert release_version.is_prerelease(f"{version}+{local_label}") == (
        release_version.is_prerelease(version)
    ), "classification depends only on the public version"


@given(
    base=_BASE_VERSION,
    marker=st.sampled_from(("a", "b", "rc", ".dev", ".post")),
    number=st.integers(min_value=0, max_value=9999),
    local_label=_LOCAL_LABEL,
)
def test_release_stage_markers_keep_their_classification(
    base: str, marker: str, number: int, local_label: str
) -> None:
    """Early markers remain early and post-releases stay final with local labels."""
    version = f"{base}{marker}{number}+{local_label}"
    assert release_version.is_prerelease(version) == (marker != ".post"), (
        "public stage determines classification despite any local label"
    )


@given(version=_VERSION)
def test_exact_version_tag_is_accepted(version: str) -> None:
    """The canonical tag is the literal version with one leading ``v``."""
    release_version.validate_tag_version(f"v{version}", version)


def _inventory_documents(name: str, digest: str) -> tuple[str, str]:
    """Encode one candidate into both remote inventory representations.

    Returns
    -------
    tuple[str, str]
        PEP 691 and GitHub asset documents for the same candidate.
    """
    index = json.dumps({
        "files": [
            {
                "filename": name,
                "hashes": {"sha256": digest},
                "url": "https://files.pythonhosted.org/artefact.whl",
            }
        ]
    })
    release = json.dumps({"assets": [{"name": name, "digest": f"sha256:{digest}"}]})
    return index, release


def _assert_inventories_rejected(name: str, digest: str) -> None:
    """Require both parsers to reject the same invalid candidate."""
    index, release = _inventory_documents(name, digest)
    with pytest.raises(ReleaseAssetError):
        parse_pep691_index(index, "https://pypi.org/simple/buildlimits/")
    with pytest.raises(ReleaseAssetError):
        parse_github_asset_digests(release)


@given(
    version=_VERSION,
    mutation=st.sampled_from(("missing-v", "extra-prefix", "extra-suffix")),
    text=st.text(
        alphabet=string.ascii_letters + string.digits, min_size=1, max_size=20
    ),
)
def test_nonmatching_version_tags_are_rejected(
    version: str, mutation: str, text: str
) -> None:
    """Removing or adding tag text cannot pass the exact version gate."""
    match mutation:
        case "missing-v":
            tag = version
        case "extra-prefix":
            tag = f"{text}v{version}"
        case "extra-suffix":
            tag = f"v{version}{text}"
        case _:
            raise AssertionError(f"unknown tag mutation: {mutation}")

    with pytest.raises(ValueError, match="does not match pyproject"):
        release_version.validate_tag_version(tag, version)


@given(name=_INVALID_NAME)
def test_inventory_parsers_reject_paths_and_invalid_filename_characters(
    name: str,
) -> None:
    """Inventory names must be safe basenames with only allowed characters."""
    digest = "a" * 64
    _assert_inventories_rejected(name, digest)


@given(suffix=st.text(alphabet=_SAFE_CHARACTERS, max_size=24))
def test_repeated_dots_in_a_plain_basename_are_not_path_traversal(
    suffix: str,
) -> None:
    """Only path separators make ``..`` traversal; dots alone are basename text."""
    name = f"artefact..{suffix}.whl"
    digest = "b" * 64
    index, release = _inventory_documents(name, digest)

    assert name in parse_pep691_index(index, "https://pypi.org/simple/buildlimits/"), (
        "a safe basename with adjacent dots was rejected"
    )
    assert parse_github_asset_digests(release) == {name: digest}, (
        "GitHub rejected a safe basename with adjacent dots"
    )


@given(name=_SAFE_NAME, digest=_INVALID_SHA256)
def test_inventory_parsers_reject_non_sha256_digests(name: str, digest: str) -> None:
    """Both remote inventory formats require exactly 64 hexadecimal digits."""
    _assert_inventories_rejected(name, digest)


@given(
    expected=st.sets(_SAFE_NAME, max_size=20), present=st.sets(_SAFE_NAME, max_size=20)
)
def test_missing_names_is_the_sorted_set_difference(
    expected: set[str], present: set[str]
) -> None:
    """Only expected names absent from the destination are reported."""
    assert missing_names(expected, present) == sorted(expected - present), (
        "release guard preserves the expected state"
    )


@given(
    name=_SAFE_NAME,
    pypi_digest=_SHA256,
    candidate_state=st.sampled_from(("different", "digestless", "missing")),
)
def test_each_bad_candidate_digest_produces_one_problem(
    name: str, pypi_digest: str, candidate_state: str
) -> None:
    """One absent, digest-less or differing candidate yields one diagnostic."""
    matching_name = f"{name}.other"
    pypi_files = {
        name: PypiFile(pypi_digest, "https://files.pythonhosted.org/artefact.whl"),
        matching_name: PypiFile(
            pypi_digest, "https://files.pythonhosted.org/other.whl"
        ),
    }
    candidate_assets: dict[str, str | None] = {matching_name: pypi_digest}
    match candidate_state:
        case "different":
            replacement = "0" if pypi_digest[0] != "0" else "1"
            candidate_assets[name] = replacement + pypi_digest[1:]
        case "digestless":
            candidate_assets[name] = None

    problems = digest_mismatches((name, matching_name), pypi_files, candidate_assets)

    assert len(problems) == 1, "one bad asset produces exactly one problem"
    assert problems[0].startswith(name), "the problem identifies the bad asset"


@given(name=_SAFE_NAME)
def test_missing_pypi_candidate_has_one_problem(name: str) -> None:
    """An expected name absent from PyPI produces one missing-source diagnostic."""
    assert digest_mismatches((name,), {}, {}) == [f"{name} is missing from PyPI"], (
        "release guard preserves the expected state"
    )
