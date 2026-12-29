"""Generate alternate cache control histories and malformed accounting results.

Each history begins with a detached grant. A stop request only enters
quiescence. Its first tick installs the barrier, which protects subsequent
stop and accounting attempts until the service proves empty.
"""

import contextlib
import tempfile
from pathlib import Path
from unittest import mock

import hypothesis as hp
import pytest
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from test_cache_capabilities import RemoteCache, _selected

from buildlimits import cache_backend, cache_backends
from buildlimits.effects import Launch, ReturnToken


@hp.given(
    value=st.one_of(st.integers(), st.booleans(), st.floats(), st.none(), st.text())
)
@hp.example(value=0)
@hp.example(value=False)
@hp.example(value=0.0)
@hp.example(value=2**128)
@hp.example(value=-1)
def test_empty_requires_an_exact_integer_zero(value: object) -> None:
    """A false or zero-like result cannot retire the restart barrier."""
    remote = RemoteCache()
    with mock.patch.object(remote, "accounted_drain", return_value=value):
        if type(value) is int and value == 0:
            cache_backend.require_empty(remote)
        else:
            with pytest.raises(cache_backend.CacheError):
                cache_backend.require_empty(remote)


@pytest.mark.parametrize("in_scope", [True, False])
@pytest.mark.parametrize("owner", ["none", "same", "other"])
def test_control_identity(*, in_scope: bool, owner: str) -> None:
    """Detached control must match by identity even for equal services."""
    composition = RemoteCache(in_scope_work=in_scope)
    control = {
        "none": None,
        "same": composition,
        "other": RemoteCache(in_scope_work=in_scope),
    }[owner]
    if owner == ("none" if in_scope else "same"):
        selected = cache_backends.Backends(composition, control)
        assert selected.managed is control, "preserve the chosen control port"
    else:
        with pytest.raises(ValueError, match="control port"):
            cache_backends.Backends(composition, control)


class RemoteRecovery(RuleBasedStateMachine):
    """Vary service faults independently of recovery and drain polling."""

    def __init__(self) -> None:
        """Retain one cached group's token after its client exits."""
        super().__init__()
        self.resources = contextlib.ExitStack()
        directory = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        patcher = self.resources.enter_context(pytest.MonkeyPatch.context())
        self.marker = directory / "hold"
        self.remote = RemoteCache(restart_barrier=self.marker, load=1)
        self.supervisor = self.resources.enter_context(
            _selected(patcher, directory, self.remote)
        )
        self.supervisor.server.refresh_cache_mode()
        ledger = self.supervisor.admission
        ledger.submit(1, cacheable=True)
        assert ledger.token_arrived(b"x") == [Launch(1, "g1", cached=True)], (
            "the initial group delegates to the remote cache"
        )
        ledger.group_emptied("g1")
        self.now = 0.0
        self.restarts = 0
        self.retained = True

    def teardown(self) -> None:
        """Close the supervisor before restoring selection and deleting state."""
        self.resources.close()
        assert not self.marker.parent.exists(), (
            "release the isolated recovery directory"
        )

    @rule()
    def request(self) -> None:
        """Try to start or join a recovery transaction."""
        self.supervisor.recovery.request("manual", self.now)

    @rule()
    def tick(self) -> None:
        """Advance beyond the retry interval and drive a due step."""
        self.now += 61.0
        self.remote.simulate_watchdog_restart()
        self.supervisor.recovery.tick(self.now)

    @rule()
    def toggle_stop(self) -> None:
        """Change whether the control port accepts a stop."""
        self.remote.refuse_stop = not self.remote.refuse_stop

    @rule()
    def toggle_accounting(self) -> None:
        """Lose or restore visibility of remaining work."""
        self.remote.broken = not self.remote.broken

    @rule(load=st.integers(min_value=0, max_value=8))
    def set_load(self, load: int) -> None:
        """Change the reported number of detached jobs."""
        self.remote.load = load

    @rule()
    def toggle_reachability(self) -> None:
        """Probe composition after an endpoint transition."""
        self.remote.reachable = not self.remote.reachable
        self.supervisor.server.refresh_cache_mode()

    @rule()
    def poll(self) -> None:
        """Check release decisions against the reading at the time of polling."""
        effects = self.supervisor.server.release_drained_tokens()
        unsafe = self.remote.broken or self.remote.load != 0
        if unsafe or not self.retained:
            assert not effects, "only known empty work can release a held grant"
        if effects:
            assert effects == [ReturnToken(b"x")], "return the original grant once"
            self.retained = False

    @invariant()
    def preserve_ownership(self) -> None:
        """Check exclusion, restart evidence and grant conservation every step."""
        phase = self.supervisor.recovery.describe(self.now)["phase"]
        if phase in {"stopping", "accounting", "restarting"}:
            assert self.marker.exists(), "stop and accounting require exclusion"
        if self.remote.restarts != self.restarts:
            assert self.remote.accounted, "a fresh empty proof precedes restart"
            self.remote.accounted = False
            self.restarts = self.remote.restarts
        count = self.supervisor.admission.counts().server_drain
        assert count == int(self.retained), "a grant cannot silently disappear"


TestRemoteRecovery = RemoteRecovery.TestCase
TestRemoteRecovery.settings = hp.settings(
    max_examples=300, stateful_step_count=50, deadline=None
)
