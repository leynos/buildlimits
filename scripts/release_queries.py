"""Translate release discovery into GitHub and PyPI client operations.

The CLI supplies a command runner and retry timing. These adapters own HTTP
status decoding, temporary response files and GitHub JSON. The index policy
receives validated inventories and decides only when expected files appear.
Draft queries return typed presence. release_draft composes retries and writes.
"""

import json
import tempfile
import typing as typ
from http import HTTPStatus
from pathlib import Path

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_commands import require_success
from scripts.release_curl import SIMPLE_INDEX_CURL_ARGUMENTS
from scripts.release_metadata import parse_github_asset_digests, parse_pep691_index
from scripts.release_ports import DraftState

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result

_SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json"


def fetch_index_once(
    url: str, runner: cabc.Callable[[list[str]], Result]
) -> tuple[int, str]:
    """Fetch an index, for example HTTP 404 returns (404, "").

    Return the HTTP status and the PEP 691 body for a successful lookup.

    Returns
    -------
    tuple[int, str]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    # Curl can truncate a partial response on retry only with seekable output.
    with tempfile.TemporaryDirectory() as directory:
        response = Path(directory) / "index.json"
        result = runner([
            *SIMPLE_INDEX_CURL_ARGUMENTS,
            "--header",
            f"Accept: {_SIMPLE_ACCEPT}",
            "--output",
            str(response),
            url,
        ])
        require_success(result, "curl Simple index request")
        try:
            status = int(result.stdout)
        except ValueError as error:
            msg = "curl did not report an HTTP status for the Simple index"
            raise ReleaseAssetError(msg) from error
        body = response.read_text(encoding="utf-8") if status == HTTPStatus.OK else ""
    return status, body


def lookup_draft(
    tag: str, repository: str, runner: cabc.Callable[[list[str]], Result]
) -> DraftState:
    """Read all releases, e.g. an empty authenticated inventory is ABSENT.

    Successful paginated inventories include unpublished drafts visible to the
    workflow token. A failed request never establishes absence, including a
    repository 404. The repository is bound explicitly by CLI composition.

    Returns
    -------
    DraftState
        Whether a validated inventory includes the requested tag.

    Raises
    ------
    ReleaseAssetError
        If pagination does not return the expected release objects.
    """
    result = runner([
        "gh",
        "api",
        "--method",
        "GET",
        "--paginate",
        "--slurp",
        f"repos/{repository}/releases?per_page=100",
    ])
    require_success(result, "gh release inventory")
    try:
        pages = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        msg = "invalid GitHub release inventory"
        raise ReleaseAssetError(msg) from error
    tags = _release_tags(pages)
    return DraftState.FOUND if tag in tags else DraftState.ABSENT


def _release_tags(pages: object) -> set[str]:
    """Decode paginated tags, e.g. [[{"tag_name": "v3"}]] yields {"v3"}.

    Returns
    -------
    set[str]
        Tags from every successful inventory page.

    Raises
    ------
    ReleaseAssetError
        If a page or release record has an unexpected shape.
    """
    if not isinstance(pages, list) or not pages:
        msg = "invalid GitHub release inventory pages"
        raise ReleaseAssetError(msg)
    return {_release_tag(record) for page in pages for record in _release_page(page)}


def _release_page(page: object) -> list[object]:
    """Decode one page, e.g. [] is a valid empty inventory page.

    Returns
    -------
    list[object]
        Release records awaiting identity validation.

    Raises
    ------
    ReleaseAssetError
        If pagination contains a non-array response.
    """
    if not isinstance(page, list):
        msg = "invalid GitHub release inventory pagination"
        raise ReleaseAssetError(msg)
    return page


def _release_tag(record: object) -> str:
    """Read one tag identity, e.g. an empty tag name is refused.

    Returns
    -------
    str
        Nonempty tag name from a release record.

    Raises
    ------
    ReleaseAssetError
        If a record lacks an explicit nonempty tag identity.
    """
    if not isinstance(record, dict):
        msg = "invalid GitHub release inventory record"
        raise ReleaseAssetError(msg)
    tag = record.get("tag_name")
    if not isinstance(tag, str) or not tag:
        msg = "invalid GitHub release inventory tag"
        raise ReleaseAssetError(msg)
    return tag


def release_assets(
    tag: str, runner: cabc.Callable[[list[str]], Result]
) -> tuple[dict[str, str | None], bool]:
    """Read digests and draft state, e.g. an empty draft returns ({}, True).

    Returns
    -------
    tuple[dict[str, str | None], bool]

    """
    result = runner(["gh", "release", "view", tag, "--json", "assets,isDraft"])
    require_success(result, "gh release view")
    return parse_github_asset_digests(result.stdout), json.loads(result.stdout).get(
        "isDraft"
    ) is True


def read_inventory(
    url: str, fetch: cabc.Callable[[str], tuple[int, str]]
) -> dict[str, PypiFile]:
    """Decode an index response, for example a missing project returns {}.

    Returns
    -------
    dict[str, PypiFile]
        Validated inventory for a successful response.

    Raises
    ------
    ReleaseAssetError
        If the index returns an unexpected status or malformed metadata.
    """
    status, body = fetch(url)
    if status == HTTPStatus.NOT_FOUND:
        return {}
    if status == HTTPStatus.OK:
        return parse_pep691_index(body, url)
    msg = f"PyPI Simple index returned HTTP {status}"
    raise ReleaseAssetError(msg)
