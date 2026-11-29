"""Filesystem rules shared by the cache adapters.

A store that does not exist yet is usable when its nearest existing parent is
writable, because both in-scope caches create their store on first use. A
dangling symlink is the exception: the store cannot be created through it,
however writable its textual parent is.
"""

from pathlib import Path

from buildlimits.cache_paths import is_writable


def test_a_missing_store_under_a_writable_parent_is_usable(tmp_path: Path) -> None:
    """First use is accepted, because the cache creates its store."""
    assert is_writable(tmp_path / "missing" / "store"), (
        "a store below a writable parent can be created"
    )


def test_a_dangling_symlink_store_is_not_usable(tmp_path: Path) -> None:
    """A symlink whose target cannot be created does not make a store."""
    store = tmp_path / "store"
    store.symlink_to(tmp_path / "missing" / "store")

    assert not is_writable(store), (
        "the writable parent cannot be used through a dangling symlink"
    )
