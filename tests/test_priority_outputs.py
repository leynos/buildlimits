"""Check the lexical boundary used for build-script probe outputs.

Exercise the output list independently of compiler argument parsing so a
missing destination cannot be mistaken for an empty, successful check.
"""

import pytest

from buildlimits.priority_outputs import confined_outputs


@pytest.mark.parametrize(
    ("paths", "directory", "expected"),
    [
        ([], "out", False),
        (["-"], "", False),
        (["-"], "out", True),
        (["out"], "/work/out", True),
        (["-", "out/nested/../a=b"], "/work/out", True),
        (["out/one", "out/../two"], "out", False),
        (["out-sibling/one"], "out", False),
        (["/../../out/file"], "/out", True),
        (["/work/out/file"], "out/nested/..", True),
        (["//work/out/file"], "/work/out", False),
        (["//work/out/file"], "/", True),
        (["out//./file"], "out", True),
    ],
)
def test_all_destinations_must_be_confined(
    paths: list[str], directory: str, *, expected: bool
) -> None:
    """Resolve relative outputs against the requester's working directory."""
    assert confined_outputs(paths, directory, "/work") is expected, (
        "every output must be accounted for"
    )
