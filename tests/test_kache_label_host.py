"""Opt-in checks that per-request kache labels hold against a real kache.

The unit suites script kache's event log; this module drives a real daemon and
client. A request is composed by the supervisor with :class:`KacheLabels`,
compiled through the real client and joined to the log kache itself wrote. Each
case pins one claim of ADR 014 D8:

- a cold request is a ``miss`` and its replay a ``hit``;
- four concurrent requests of one crate yield one ``miss`` and three requests
  that are *withheld*, never labelled ``hit``, because a hit carries no
  identity to tell them apart;
- a kache client the supervisor did not admit makes the request ambiguous.

See ``docs/adrs/adr-0014-per-request-cache-outcome-labels.md``.
"""

import concurrent.futures as cf
import subprocess
import typing as typ
from pathlib import Path

import pytest
from kache_host import _private_daemon, kache_host_marks
from request_helpers import compose_spec, launch_pending
from supervisor_helpers import _empty_runner
from test_kache_real_binary import _argv, _compile, _installation

from buildlimits.effects import Exit
from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import KacheLabels
from buildlimits.outcome_request_label import KacheEvidence
from buildlimits.supervisor import Supervisor
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.launch import LaunchSpec

pytestmark = kache_host_marks()


class _Deployment:
    """A private daemon, its store and a labeller over the store's log."""

    def __init__(
        self,
        supervisor: Supervisor,
        environment: dict[str, str],
        source: Path,
        root: Path,
    ) -> None:
        """Bind the composition root to the deployment it composes for."""
        self.supervisor = supervisor
        self.environment = environment
        self.source = source
        self.root = root
        self.labels = KacheLabels(
            Path(environment["KACHE_CACHE_DIR"]) / "events.jsonl", reader=OSFileReader()
        )
        self.labels.start()
        supervisor.groups.labels = self.labels

    def spec(self, group: str, name: str) -> LaunchSpec:
        """Compose one admitted request into its own output directory."""
        out = self.root / f"out-{group}"
        out.mkdir()
        entry = launch_pending(_argv(self.source, out, name), self.environment)
        entry.group_id = group
        return compose_spec(self.supervisor.groups, entry, cached=True)

    def run(self, spec: LaunchSpec) -> subprocess.CompletedProcess[str]:
        """Run one composed request to completion."""
        return _compile(spec, self.environment)

    def end(self, group: str, code: int) -> KacheEvidence:
        """Collect one group's evidence as the supervisor does at scope-empty."""
        evidence = self.labels.take(group, Exit(code=code, signal=None))
        assert isinstance(evidence, KacheEvidence), "kache groups report event evidence"
        return evidence


@pytest.fixture
def deployment(tmp_path: Path) -> cabc.Iterator[_Deployment]:
    """Run a private daemon for one test and stop it afterwards."""
    executable, environment, source, settings = _installation(tmp_path)
    supervisor = Supervisor(settings, UserManager(_empty_runner), clock=lambda: 0.0)
    try:
        with _private_daemon(executable, environment, tmp_path / "kache-daemon.log"):
            yield _Deployment(supervisor, environment, source, tmp_path)
    finally:
        supervisor.close()


def test_a_cold_request_is_a_miss_and_its_replay_a_hit(
    deployment: _Deployment,
) -> None:
    """Sequential requests are each labelled from kache's own event."""
    cold = deployment.spec("g1", "cold-warm")
    assert deployment.run(cold).returncode == 0, "the cold compile succeeds"
    assert deployment.end("g1", 0).verdict == "miss", "the miss rebuilt its directory"
    warm = deployment.spec("g2", "cold-warm")
    assert deployment.run(warm).returncode == 0, "the replay succeeds"
    assert deployment.end("g2", 0).verdict == "hit", "the replay ran no compiler"


def test_concurrent_requests_of_one_crate_are_never_guessed_as_hits(
    deployment: _Deployment,
) -> None:
    """One request misses, and the three that were served from it are withheld."""
    specs = [deployment.spec(f"g{n}", "shared") for n in range(1, 5)]
    environment = deployment.environment
    with cf.ThreadPoolExecutor(max_workers=len(specs)) as pool:
        futures = [
            pool.submit(
                subprocess.run,
                spec.argv,
                env={**environment, **spec.env},
                cwd=spec.cwd,
                capture_output=True,
                timeout=300,
                check=False,
            )
            for spec in specs
        ]
        codes = [future.result().returncode for future in futures]
    assert codes == [0, 0, 0, 0], "every concurrent request succeeds"
    verdicts = sorted(deployment.end(f"g{n}", 0).verdict for n in range(1, 5))
    assert verdicts == ["kache_ambiguous"] * 3 + ["miss"], (
        "exactly one miss is attributable and no hit is fabricated"
    )


def test_a_client_the_supervisor_did_not_admit_withholds_the_label(
    deployment: _Deployment,
) -> None:
    """A foreign writer of the same crate makes the admitted request ambiguous."""
    admitted = deployment.spec("g1", "foreign")
    foreign = deployment.spec("g2", "foreign")
    assert deployment.run(admitted).returncode == 0, "the admitted request succeeds"
    assert deployment.run(foreign).returncode == 0, "the stranger succeeds"
    deployment.labels.discard("g2")
    assert deployment.end("g1", 0).verdict == "kache_ambiguous", (
        "two events for one admitted request are never a label"
    )
