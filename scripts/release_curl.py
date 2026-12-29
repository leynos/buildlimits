"""Static curl arguments for HTTPS-only release reads.

SIMPLE_INDEX_CURL_ARGUMENTS lets release_queries fetch the PyPI Simple index,
including its HTTP status for typed decoding. PYPI_DOWNLOAD_CURL_ARGUMENTS
lets release_commands.download_pypi_file obtain canonical distribution bytes.
The caller supplies the output path and an overall Python-side deadline.
Both tuples bound attempts and retries. The download tuple uses --globoff so
bracket ranges and brace lists in a URL remain one literal HTTPS location.
"""

SIMPLE_INDEX_CURL_ARGUMENTS = (
    "curl",
    "--silent",
    "--show-error",
    "--location",
    "--proto",
    "=https",
    "--proto-redir",
    "=https",
    "--retry",
    "5",
    "--retry-all-errors",
    "--retry-delay",
    "2",
    "--retry-max-time",
    "90",
    "--connect-timeout",
    "10",
    "--max-time",
    "30",
    "--globoff",
    "--write-out",
    "\\n%{http_code}",
)

PYPI_DOWNLOAD_CURL_ARGUMENTS = (
    "curl",
    "--silent",
    "--show-error",
    "--location",
    "--globoff",
    "--proto",
    "=https",
    "--proto-redir",
    "=https",
    "--fail",
    "--retry",
    "5",
    "--retry-all-errors",
    "--retry-delay",
    "2",
    "--retry-max-time",
    "300",
    "--connect-timeout",
    "10",
    "--max-time",
    "300",
    "--output",
)
