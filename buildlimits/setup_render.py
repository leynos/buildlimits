"""Render standalone unit templates from resolved options and commands.

setup_cli supplies installed script paths and the cache executable. Rendering
quotes systemd arguments and produces destination text without publishing it.
Retention defaults remain owned by outcome_retention.
"""

import json
import typing as typ
from string import Template

from buildlimits.outcome_retention import DEFAULT_MAX_AGE_DAYS, STANDALONE_MAX_BYTES
from buildlimits.setup_contract import ARCHIVE_UNIT, CACHE_UNIT, SetupError
from buildlimits.setup_options import cache_mode

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.setup_options import SetupOptions


def argument(path: Path) -> str:
    """Quote one ExecStart argument, doubling e.g. a literal percent sign.

    Returns
    -------
    str
        A single systemd word.

    Raises
    ------
    SetupError
        For unsupported path characters.
    """
    if not str(path).isprintable() or "$" in str(path):
        message = f"Unsupported systemd path (control character or dollar): {path!r}"
        raise SetupError(message)
    return json.dumps(str(path), ensure_ascii=False).replace("%", "%%")


def _settings(options: SetupOptions, binary: Path | None) -> dict[str, str]:
    """Render the selected configuration from resolved paths only.

    Returns
    -------
    dict[str, str]
        Template fields, e.g. cache=direct without cache flags.

    """
    mode = cache_mode(options)
    lines = _render_options(options, binary)
    return {
        "pool": "guildmaster" if options.guildmaster else "local",
        "slots": str(options.slots),
        "cache": mode,
        "cache_unit": CACHE_UNIT if options.sccache else "",
        "server": argument(binary) if binary else "",
        "options": "\n".join(lines),
    }


def _render_options(options: SetupOptions, binary: Path | None) -> list[str]:
    """Format optional TOML settings, e.g. an explicit cache daemon.

    Returns
    -------
    list[str]
    """
    lines = []
    if options.guildmaster:
        lines.append(
            f"device = {json.dumps(str(options.guildmaster), ensure_ascii=False)}"
        )
    if binary:
        mode = cache_mode(options)
        lines.append(
            f"{mode}_executable = {json.dumps(str(binary), ensure_ascii=False)}"
        )
    if options.kache:
        lines.append(
            f"kache_socket = {json.dumps(str(options.kache), ensure_ascii=False)}"
        )
    lines.extend(_history_settings(options))
    return lines


def _history_settings(options: SetupOptions) -> list[str]:
    """Select archive settings, e.g. recording with a 30-day retention.

    Returns
    -------
    list[str]
    """
    if options.history:
        return [
            'cache_outcomes = "record"',
            f"cache_outcomes_max_age_days = {DEFAULT_MAX_AGE_DAYS}",
            f"cache_outcomes_max_bytes = {STANDALONE_MAX_BYTES}",
        ]
    return []


def render(
    options: SetupOptions, root: Path, fields: dict[str, str], assets: Path
) -> dict[Path, str]:
    """Render the selected configuration and units from the installed wheel.

    Returns
    -------
    dict[Path, str]
        Destination and text for each file, e.g. the parent slice.

    Raises
    ------
    OSError
        If filesystem or kernel inspection fails.
    """  # ruff: ignore[extraneous-docstring-exception] - called readers raise these errors.
    config = root / "buildlimits/supervisor.toml"
    fields = {**fields, "config": argument(config)}
    files = {}
    for asset in sorted(assets.iterdir()):
        if not _include_asset(asset, options):
            continue
        path = config if asset.suffix == ".toml" else root / "systemd/user" / asset.name
        files[path] = Template(asset.read_text(encoding="utf-8")).substitute(fields)
    return files


def asset_fields(
    options: SetupOptions, binary: Path | None, scripts: cabc.Mapping[str, Path]
) -> dict[str, str]:
    """Quote installer paths for systemd, including e.g. a user-site script.

    Returns
    -------
    dict[str, str]
        Substitutions shared by the selected templates.
    """
    fields = _settings(options, binary)
    fields.update({key: argument(path) for key, path in scripts.items()})
    return fields


def _include_asset(asset: Path, options: SetupOptions) -> bool:
    """Select optional templates, for example history adds an archive timer.

    Returns
    -------
    bool
    """
    if asset.name == CACHE_UNIT:
        return options.sccache
    if asset.stem == ARCHIVE_UNIT:
        return options.history
    return True
