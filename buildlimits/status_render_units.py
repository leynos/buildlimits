"""Render the ``units`` section of the status document.

The section is quiet when every buildlimits unit is healthy, so a clean host's
report is unchanged; a failed unit, a queued job or an unreadable manager each
add one line.
"""

import typing as typ

from buildlimits.status_sections import section_of

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def unit_lines(state: cabc.Mapping[str, object]) -> list[str]:
    """Describe failed units, pending jobs and an unreadable manager.

    Parameters
    ----------
    state : Mapping[str, object]
        The status document, with or without a ``units`` section.

    Returns
    -------
    list[str]
        Zero or more lines.

    Examples
    --------
    >>> failed = [{"unit": "a.service", "sub_state": "failed"}]
    >>> unit_lines({"units": {"failed": failed}})
    ['failed unit a.service: failed']
    >>> unit_lines({})
    []
    """
    units = section_of(state, "units")
    if units is None:
        return []
    lines = [
        f"failed unit {item.get('unit')}: {item.get('sub_state')}"
        for item in _items(units, "failed")
    ]
    lines.extend(
        f"pending job on {item.get('unit')}: {item.get('type')} ({item.get('state')})"
        for item in _items(units, "jobs")
    )
    if units.get("error"):
        lines.append(f"units unreadable: {units['error']}")
    return lines


def _items(
    units: cabc.Mapping[str, object], key: str
) -> list[cabc.Mapping[str, object]]:
    """Read a list of mappings, ignoring anything malformed.

    Returns
    -------
    list[Mapping[str, object]]
        The well-formed entries, empty when the key is absent or not a list.
    """
    value = units.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]
