"""Drive the real sccache with the compiler shim and check each request's label.

The shim design rests on how sccache 0.14 calls its compiler, so this opt-in
check runs the real client and server over a real ``rustc`` with a private
cache directory and server socket. Run it with ``make test-sccache-host``.
CI does not install sccache, so this check does not run there.
"""

import collections.abc as cabc
import shutil
from pathlib import Path

import pytest
from rustup_proxy_support import make_rustup_proxy
from sccache_host import sccache_host_marks
from sccache_label_world import World

pytestmark = [
    *sccache_host_marks(),
    pytest.mark.skipif(
        shutil.which("rustc") is None, reason="a real rustc is required"
    ),
]


@pytest.fixture
def world(tmp_path: Path) -> cabc.Iterator[World]:
    """Provide a private sccache world and stop its server afterwards."""
    instance = World(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


def test_a_cold_request_is_a_miss_and_a_warm_one_is_a_hit(world: World) -> None:
    """The shim sees a compile call only when sccache really compiled."""
    project = world.project("one")

    first = world.run(world.request(project))
    second = world.run(world.request(project))

    assert (first, second) == ("miss", "hit"), (first, second)


def test_concurrent_requests_in_separate_directories_are_labelled_apart(
    world: World,
) -> None:
    """Warm and cold requests running together each get their own label."""
    projects = [world.project(f"p{index}") for index in range(4)]
    for warm in projects[:2]:
        assert world.run(world.request(warm)) == "miss", "warming compiles once"

    requests = [world.request(project) for project in projects]
    processes = [world.start(request) for request in requests]
    results = list(map(world.finish, requests, processes, strict=True))

    assert results == ["hit", "hit", "miss", "miss"], results


def test_an_unreadable_cache_entry_falls_back_to_a_compile_miss(world: World) -> None:
    """A decompress failure makes sccache compile, which the shim reports."""
    project = world.project("one")
    assert world.run(world.request(project)) == "miss", "the entry is stored"
    for path in Path(world.env["SCCACHE_DIR"]).rglob("*"):
        if path.is_file():
            path.write_bytes(b"not a cache entry")

    result = world.run(world.request(project))

    assert result == "miss", "the failed extraction ran the compiler"


@pytest.mark.parametrize(
    ("extra", "crate_type"),
    [(("-C", "incremental=incr"), "lib"), ((), "bin")],
    ids=["incremental", "bin"],
)
def test_requests_sccache_cannot_cache_are_classified_from_the_argv(
    world: World, extra: tuple[str, ...], crate_type: str
) -> None:
    """The client compiles these itself, so the argv decides, never a miss."""
    project = world.project("one")
    (project / "src" / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")

    result = world.run(world.request(project, extra=extra, crate_type=crate_type))

    assert result == "declined", result


def test_a_rustup_proxy_is_never_wrapped(world: World, tmp_path: Path) -> None:
    """The request keeps its own argv and counts a fallback, with no shim."""
    proxy = make_rustup_proxy(tmp_path / "proxy")
    request = world.request(world.project("one"), compiler=str(proxy))

    plan = world.labels.compose(request.argv, world.env, request.group_id)

    assert not plan.is_labelled, "a proxy is left to the counter window"
    assert plan.argv == request.argv, "the argv is untouched"
    assert world.labels.fallbacks == {"shim_unavailable": 1}, world.labels.fallbacks
