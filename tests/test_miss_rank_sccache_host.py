"""Drive the real sccache and check a cache-miss compile runs at its ranked score.

sccache runs a miss as a direct child of its server, so without the shim it
would carry the server's score. This opt-in check runs the real client and
server over a real ``rustc`` and reads the score the compile actually started
with. Run it with ``make test-sccache-host``.
"""

import collections.abc as cabc
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import hypothesis as hy
import pytest
from hypothesis import strategies as st
from sccache_host import sccache_host_marks
from test_request_label_sccache_host import World

from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import NO_LABELS, RankingOnly

pytestmark = [
    *sccache_host_marks(),
    pytest.mark.skipif(
        shutil.which("rustc") is None, reason="a real rustc is required"
    ),
]


class RankedWorld(World):
    """A private world whose compiler records the score each compile started at."""

    def __init__(self, root: Path, ranking: Ranking | None) -> None:
        """Start the server, then put a recording wrapper in front of rustc.

        Parameters
        ----------
        root : Path
            The private directory for the server, cache and shims.
        ranking : Ranking | None
            How to rank compiles, or None not to.
        """
        super().__init__(
            root,
            (
                NO_LABELS
                if ranking is None
                else RankingOnly(root / "runtime", ranking=ranking)
            ),
        )
        self.record = root / "compile-scores"
        wrapper = root / "wrapper" / "rustc"
        wrapper.parent.mkdir()
        # Only the real compile has ``--out-dir`` and no ``--print``.
        wrapper.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" --print "*) ;; *" --out-dir "*)\n'
            f'  cat /proc/self/oom_score_adj >> "{self.record}" ;; esac\n'
            f'exec "{self.rustc}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        self.rustc = str(wrapper)

    def compile_scores(self) -> list[int]:
        """Return the score each real compile started with, oldest first."""
        if not self.record.exists():
            return []
        return [int(line) for line in self.record.read_text("ascii").split()]

    def compile_once(self) -> str:
        """Run one request over the world's project and return its label."""
        project = self.root / "one"
        if not project.exists():
            project = self.project("one")
        return self.run(self.request(project))

    def rerank(self, score: int) -> None:
        """Compose later requests with a different score, over the same cache.

        Parameters
        ----------
        score : int
            The target for later requests.
        """
        ranking = Ranking(score, self.root / "oom-rank.report")
        self.labels = RankingOnly(self.root / "runtime", ranking=ranking)

    def poll_rank_refusal(self) -> None:
        """Collect a completed miss's ranking refusal after the client exits."""
        if isinstance(self.labels, RankingOnly):
            self.labels.report_refusals()


type MakeWorld = cabc.Callable[..., RankedWorld]


@pytest.fixture
def make_world(tmp_path: Path) -> cabc.Iterator[MakeWorld]:
    """Provide a factory for private worlds, stopping every server afterwards.

    Parameters
    ----------
    tmp_path : Path
        Holds one directory per world.
    """
    worlds: list[RankedWorld] = []

    def build(name: str, score: int | None) -> RankedWorld:
        """Build a world ranking at ``score``, or not ranking when ``None``."""
        root = tmp_path / name
        root.mkdir()
        ranking = None if score is None else Ranking(score, root / "oom-rank.report")
        worlds.append(RankedWorld(root, ranking))
        return worlds[-1]

    try:
        yield build
    finally:
        for world in worlds:
            world.close()


def test_a_miss_compile_runs_at_the_configured_score(
    make_world: MakeWorld, base_score: int
) -> None:
    """The server's child is raised to the score the supervisor passed."""
    target = max(0, base_score) + 7
    world = make_world("ranked", target)

    world.compile_once()

    assert world.compile_scores() == [target], world.compile_scores()


def test_without_ranking_the_miss_inherits_the_servers_score(
    make_world: MakeWorld, base_score: int
) -> None:
    """The control: it is the shim, not the environment, that raises the score."""
    world = make_world("plain", None)

    world.compile_once()

    assert world.compile_scores() == [base_score], world.compile_scores()


def test_a_hit_runs_no_compile_whatever_the_score(
    make_world: MakeWorld, base_score: int
) -> None:
    """The score is not in the cache key: a different one still hits."""
    floor = max(0, base_score)
    world = make_world("keyed", floor + 3)
    world.compile_once()
    world.rerank(floor + 9)

    world.compile_once()

    assert world.compile_scores() == [floor + 3], (
        "the second score must not miss the cache, so only one compile ran"
    )


@hy.settings(max_examples=5, deadline=None, derandomize=True)
@hy.given(
    scores=st.lists(st.integers(min_value=0, max_value=1000), min_size=1, max_size=5)
)
def test_a_hit_never_compiles_for_generated_score_changes(
    scores: list[int],
) -> None:
    """Every generated score still addresses the same cached compile."""
    base_score = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    if base_score > 980:
        pytest.skip("the test process is already ranked at the top")
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "generated"
        root.mkdir()
        target = max(0, base_score) + 3
        world = RankedWorld(root, Ranking(target, root / "oom-rank.report"))
        try:
            world.compile_once()
            for score in scores:
                world.rerank(score)
                world.compile_once()

            assert world.compile_scores() == [target], scores
        finally:
            world.close()


def test_a_refused_write_leaves_the_build_intact(
    make_world: MakeWorld, base_score: int, tmp_path: Path
) -> None:
    """An out-of-range target is reported while the build remains intact."""
    world = make_world("refused", 5000)

    world.compile_once()

    assert world.compile_scores() == [base_score], "the compile ran, unranked"
    world.poll_rank_refusal()
    report = tmp_path / "refused" / "oom-rank.report"
    assert report.read_text(encoding="ascii") == "invalid\n", (
        "the out-of-range score is visible"
    )
    assert list((tmp_path / "refused" / "one").glob("out*/*")), (
        "the compiler's artefacts were produced"
    )


def test_a_refused_miss_does_not_poison_a_hit(
    make_world: MakeWorld, tmp_path: Path
) -> None:
    """No channel warning can be cached on the miss and replayed on the hit."""
    world = make_world("blocked", 5000)
    report = tmp_path / "blocked" / "oom-rank.report"
    reserve = report.with_name(report.name + ".reserve")
    project = world.project("one")
    diagnostics = []
    for attempt in ("miss", "hit"):
        request = world.request(project)
        with (tmp_path / attempt).open("w+b") as output:
            plan = world.labels.prepare_and_compose(
                request.argv, world.env, request.group_id, "/"
            )
            if attempt == "miss":
                # The channel is prepared and advertised; only now does an
                # append to it fail, as the shim's own write.
                report.unlink()
                report.mkdir()
            client = world.launch(request, plan.argv, plan.env, stderr=output.fileno())
            world.finish(request, client)
            assert client.returncode == 0, attempt
            output.seek(0)
            diagnostics.append(output.read())
        if attempt == "miss":
            assert reserve.stat().st_size == 0, "the failed append used the reserve"
            report.rmdir()
    assert len(world.compile_scores()) == 1, "the second request hit the cache"
    assert diagnostics == [b"", b""], "neither compile nor replay says anything"
