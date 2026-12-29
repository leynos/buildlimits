"""Read release files and pass parsed values to the pure inventory policy."""

import tomllib
from pathlib import Path

from cyclopts import App

from scripts.release_archive import read_source, read_wheel
from scripts.release_files import collect_distributions
from scripts.release_inventory import qualify, require_distribution_inventory
from scripts.release_inventory_values import ReleaseInventoryValues


def qualify_release(directory: Path, manifest: Path) -> None:
    """Read and qualify the built pair, e.g. dist plus pyproject.toml.

    Examples
    --------
    `qualify_release(Path("dist"), Path("pyproject.toml"))` returns None only
    after the exact wheel and sdist pass their release policy checks.

    Invalid names or archive contents raise a release error before upload.
    """
    project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
    version = project["version"]
    stem = f"buildlimits-{version}"
    distributions = collect_distributions(directory)
    filenames = tuple(path.name for path in distributions)

    # Refuse a wrong-version pair before asking archive readers to decode it.
    require_distribution_inventory(filenames, version)
    wheel_path = next(path for path in distributions if path.name.endswith(".whl"))
    source_path = next(path for path in distributions if path.name.endswith(".tar.gz"))
    wheel = read_wheel(wheel_path, stem)
    source = read_source(source_path, stem)
    qualify(
        version,
        project["scripts"],
        ReleaseInventoryValues(filenames, wheel, source),
    )


app = App()


@app.default
def main(
    directory: Path = Path("dist"), manifest: Path = Path("pyproject.toml")
) -> None:
    """Run action qualification, e.g. qualify dist against pyproject.toml.

    Examples
    --------
    `python -m scripts.release_qualification` checks the default paths and exits
    zero only when both release files qualify.
    `python -m scripts.release_qualification --directory dist --manifest pyproject.toml`
    checks the same explicit paths before upload.
    """
    qualify_release(directory, manifest)


if __name__ == "__main__":
    app()
