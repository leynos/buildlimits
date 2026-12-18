"""A compiler replaced in place must not keep its old shim (ADR 014 D2)."""

from pathlib import Path

from test_compiler_shim import _fake_compiler, _shim


def test_a_compiler_replaced_in_place_gets_a_new_shim(tmp_path: Path) -> None:
    """Give a compiler replaced in place a new shim, as sccache keys by mtime.

    ``rustup update`` and package upgrades replace the file at the same
    pathname. A shim keyed only on the pathname keeps its mtime, so a
    long-running server would reuse the previous toolchain's compiler
    information and cache keys.
    """
    root = tmp_path / "shims"
    compiler = _fake_compiler(tmp_path / "toolchains")
    before = _shim().install_shim(root, str(compiler))
    again = _shim().install_shim(root, str(compiler))

    replacement = compiler.with_name("rustc.new")
    replacement.write_text(compiler.read_text() + "# upgraded\n", encoding="utf-8")
    replacement.chmod(0o755)
    replacement.replace(compiler)
    after = _shim().install_shim(root, str(compiler))

    assert before == again, "an unchanged compiler keeps its shim"
    assert after != before, "a replaced compiler gets a new immutable shim"
