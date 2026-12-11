"""Drive the real sccache and check a cache-miss compile runs at its ranked score.

sccache runs a miss as a direct child of its server, so without the shim it
would carry the server's score. This opt-in check runs the real client and
server over a real ``rustc`` and reads the score the compile actually started
with. Run it with ``make test-sccache-host``.
"""

import collections.abc as cabc
import shutil
from pathlib import Path

import pytest
from sccache_host import sccache_host_marks
from sccache_label_world import SOURCE, World

from buildlimits.request_labels import Ranking, RequestLabels

pytestmark = [
    *sccache_host_marks(),
    pytest.mark.skipif(
        shutil.which("rustc") is None, reason="a real rustc is required"
    ),
]


class RankedWorld(World):
    """A private world whose compiler records the score each compile started at."""

    def __init__(self, root: Path, ranking: Ranking | None) -> None:
        """Start the server, then put a recording wrapper in front of rustc."""
        super().__init__(
            root,
            RequestLabels(root / "runtime", ranking=ranking, is_recording=False),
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
            (project / "src" / "lib.rs").write_text(SOURCE, encoding="utf-8")
        return self.run(self.request(project))

    def rerank(self, score: int) -> None:
        """Compose later requests with a different score, over the same cache."""
        ranking = Ranking(score, self.root / "oom-rank.report")
        self.labels = RequestLabels(
            self.root / "runtime", ranking=ranking, is_recording=False
        )


type MakeWorld = cabc.Callable[..., RankedWorld]


@pytest.fixture
def make_world(tmp_path: Path) -> cabc.Iterator[MakeWorld]:
    """Provide a factory for private worlds, stopping every server afterwards."""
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
    world = make_world("ranked", base_score + 7)

    world.compile_once()

    assert world.compile_scores() == [base_score + 7], world.compile_scores()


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
    world = make_world("keyed", base_score + 3)
    world.compile_once()
    world.rerank(base_score + 9)

    world.compile_once()

    assert world.compile_scores() == [base_score + 3], (
        "the second score must not miss the cache, so only one compile ran"
    )


def test_a_refused_write_leaves_the_build_intact(
    make_world: MakeWorld, base_score: int, tmp_path: Path
) -> None:
    """A score the kernel rejects is reported and costs the build nothing."""
    world = make_world("refused", 5000)

    world.compile_once()

    assert world.compile_scores() == [base_score], "the compile ran, unranked"
    report = tmp_path / "refused" / "oom-rank.report"
    assert report.read_text(encoding="ascii") == "unrankable\n", (
        "the refusal is visible"
    )
    assert list((tmp_path / "refused" / "one").glob("out*/*")), (
        "the compiler's artefacts were produced"
    )
