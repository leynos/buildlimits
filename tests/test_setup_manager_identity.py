"""Exercise setup's manager identity contract through public bus responses.

The fake runner keeps malformed PID and unit-path evidence at the transport
boundary. Run with pytest tests/test_setup_manager_identity.py.
"""

import json
import subprocess
import typing as typ
from unittest import mock

import pytest

from buildlimits import bus_properties, setup_activation, setup_contract

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.mark.parametrize(
    ("owner", "paths"),
    [
        ({"type": "u", "data": [0]}, {"type": "as", "data": ["/units"]}),
        ({"type": "u", "data": [True]}, {"type": "as", "data": ["/units"]}),
        ({"type": "u", "data": [-1]}, {"type": "as", "data": ["/units"]}),
        ({"type": "u", "data": ["123"]}, {"type": "as", "data": ["/units"]}),
        ({"type": "s", "data": [123]}, {"type": "as", "data": ["/units"]}),
        ({"type": "u", "data": [123]}, {"type": "s", "data": ["/units"]}),
        ({"type": "u", "data": [123]}, {"type": "as", "data": ["relative"]}),
        ({"type": "u", "data": [123]}, {"type": "as", "data": [42]}),
    ],
)
def test_setup_refuses_invalid_manager_identity(owner: object, paths: object) -> None:
    """Neither a malformed process nor a relative unit path authorizes setup."""

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Return the selected typed property from a fake bus."""
        value = paths if argv[-1] == "UnitPath" else owner
        return subprocess.CompletedProcess(list(argv), 0, json.dumps(value), "")

    with pytest.raises(bus_properties.BusQueryError):
        setup_activation.activate_and_identify_manager(run)


def test_setup_preserves_manager_search_order() -> None:
    """Query manager properties before its bus PID and retain unit precedence."""
    calls: list[list[str]] = []
    roots = ["/custom/units", "/usr/lib/systemd/user"]

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Record discovery order without accessing the real user bus."""
        calls.append(list(argv))
        value = (
            {"type": "as", "data": roots}
            if argv[-1] == "UnitPath"
            else {"type": "u", "data": [123]}
        )
        return subprocess.CompletedProcess(list(argv), 0, json.dumps(value), "")

    assert setup_activation.activate_and_identify_manager(run) == (123, roots), (
        "retain the manager identity and precedence"
    )
    assert calls[0][-1] == "UnitPath", "activate the manager before asking for its PID"
    assert calls[1][-3:] == [
        "GetConnectionUnixProcessID",
        "s",
        "org.freedesktop.systemd1",
    ], "read the process owning the manager name"


def test_invalid_discovery_is_not_retried() -> None:
    """Malformed identity evidence stops discovery without a cold-start delay."""
    sleeps: list[float] = []

    run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "not-json", ""))

    with pytest.raises(setup_contract.SetupError):
        setup_activation.activate_and_read_limits(
            runner=run, prlimit=lambda *_: (1, 65536), sleep=sleeps.append
        )
    assert not sleeps, "retry only transport-level BusCallError"


def test_bus_query_only_runs_the_supplied_read() -> None:
    """Reading a property never discovers or activates another manager owner."""
    run = mock.Mock(
        return_value=subprocess.CompletedProcess(
            [], 0, '{"type":"as","data":["/units"]}', ""
        )
    )
    value = bus_properties.read_value(
        run, "get-property", "service", "/object", "interface", "UnitPath"
    )
    run.assert_called_once_with(
        bus_properties.busctl_argv(
            "get-property", "service", "/object", "interface", "UnitPath"
        )
    )
    assert value == {"type": "as", "data": ["/units"]}, "retain the typed reply"


def test_identity_decoder_is_pure() -> None:
    """Decoding supplied evidence cannot activate or inspect the user bus."""
    with mock.patch.object(
        bus_properties, "read_value", side_effect=AssertionError("unexpected bus")
    ):
        assert bus_properties.manager_identity(
            {"type": "u", "data": [123]}, {"type": "as", "data": ["/units"]}
        ) == (123, ["/units"]), "decode the supplied observations"
        with pytest.raises(bus_properties.BusQueryError):
            bus_properties.manager_identity({}, {})
