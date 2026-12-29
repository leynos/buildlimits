"""Compiler argument translation before kache ledger commands."""

import pytest

from buildlimits.kache_request_args import parse_request
from buildlimits.kache_values import OutputDirectory


@pytest.mark.parametrize(
    ("argv", "name", "directory"),
    [
        ([], "", None),
        (["--crate-name", "x"], "x", None),
        (["--crate-name=x", "--out-dir=/o//"], "x", OutputDirectory("/o")),
        (
            ["--crate-name=first", "--crate-name", "last", "--out-dir=obj"],
            "last",
            OutputDirectory("/work/obj"),
        ),
    ],
)
def test_parse_request_preserves_final_options_and_directory_identity(
    argv: list[str], name: str, directory: OutputDirectory | None
) -> None:
    """Both option forms produce the same explicit normalized request fields."""
    parsed = parse_request(argv, "/work")
    assert (parsed.crate_name, parsed.out_dir) == (name, directory), (
        "missing fields remain unknown and relative directories use the request cwd"
    )
