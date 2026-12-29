"""Keep decoded proxy observation explicit at the request composition boundary."""

import selectors
from unittest import mock

import pytest
from request_helpers import compile_request

from buildlimits.metrics import Metrics
from buildlimits.metrics_pressure import EventForwarder
from buildlimits.metrics_schema import MAX_COUNTER
from buildlimits.protocol import encode_request
from buildlimits.proxy_observation import ProxyObservations
from buildlimits.request_connections import truncation_refusal
from buildlimits.request_observation import RequestObservation
from buildlimits.requesters import Requests


def test_truncation_classification_returns_decoded_declaration() -> None:
    """Classification returns evidence for its caller without an output callback."""
    request = compile_request(())
    frame = encode_request(request)
    _, decoded = truncation_refusal(frame[4:], 100)
    assert decoded == request, "the caller receives the complete declaration"


def test_request_observer_is_supplied_by_the_bundle() -> None:
    """A caller can retain ownership of the collector used by the request table."""
    collector = ProxyObservations(counter_ceiling=MAX_COUNTER)
    with selectors.DefaultSelector() as selector:
        requests = Requests(
            selector, lambda: 0.0, observation=RequestObservation(proxy=collector)
        )
        assert requests.proxy is collector, "use the caller's observation collector"


@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("event", ["proxy_lookup", "request_admitted"])
@pytest.mark.parametrize("warn_on_loss", [False, True])
def test_metric_warning_policy_is_independent_of_event(
    event: str, *, warn_on_loss: bool, forwarded: bool
) -> None:
    """Every catalogue event follows the same explicitly selected warning policy."""
    warning = mock.Mock()
    sink = mock.Mock(**{"emit.return_value": False})
    emitter = Metrics(sink, warn=warning)
    port = EventForwarder(emitter) if forwarded else emitter
    assert not port.emit(event, warn_on_loss=warn_on_loss), (
        "refused transport reports loss"
    )
    assert warning.call_count == int(warn_on_loss), (
        "the selected policy controls warning"
    )
