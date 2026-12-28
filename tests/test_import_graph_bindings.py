"""Check static import resolution across Python binding boundaries.

These small sources exercise the architecture scanner without executing any
host access. Each result names the dependency that crosses a policy boundary.
"""

import typing as typ

import pytest
from import_graph_test_helpers import exception_uses, runtime_imports

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("source", "visible"),
    [
        ("from typing import TYPE_CHECKING as TC, cast as TC\nif TC: import os", True),
        ("from typing import cast as TC, TYPE_CHECKING as TC\nif TC: import os", False),
        ("import typing as t, sys as t\nif t.TYPE_CHECKING: import os", True),
        (
            "import typing as t\nclass C:\n t = None\n def run(self):\n  if t.TYPE_CHECKING: import os",
            False,
        ),
        (
            "import typing as t\nclass C:\n t = None\n if t.TYPE_CHECKING: import os",
            True,
        ),
        (
            "import typing as t\ndef outer(t):\n class C:\n  def run(self):\n   if t.TYPE_CHECKING: import os",
            True,
        ),
    ],
)
def test_guard_bindings(tmp_path: Path, source: str, *, visible: bool) -> None:
    """Only genuine typing guards hide imports in the current lexical scope."""
    path = tmp_path / "policy.py"
    path.write_text(source, encoding="utf-8")
    assert ("os" in runtime_imports(path, "buildlimits", set())) == visible, source


@pytest.mark.parametrize(
    "binding",
    [
        "match value:\n  case {'enabled': TC}:",
        "match value:\n  case [*TC]:",
        "match value:\n  case {**TC}:",
        "try: raise ValueError\n except ValueError as TC:",
    ],
)
def test_captured_guard(tmp_path: Path, binding: str) -> None:
    """An exception or pattern capture supplies a runtime value."""
    path = tmp_path / "policy.py"
    path.write_text(
        f"from typing import TYPE_CHECKING as TC\ndef run(value):\n {binding}\n   if TC: import os",
        encoding="utf-8",
    )
    assert "os" in runtime_imports(path, "buildlimits", set()), binding


@pytest.mark.parametrize(
    ("source", "detected"),
    [
        ("def decode(P): return P().read_text()", False),
        ("def decode():\n P = Decoder\n return P().read_text()", False),
        ("decode = lambda P: P().read_text()", False),
        ("def decode(): return P('a').read_text()", True),
        ("class C:\n P = None\n def run(self): return P('a').read_text()", True),
    ],
)
def test_constructor_scope(tmp_path: Path, source: str, *, detected: bool) -> None:
    """A local constructor shadow does not create a filesystem dependency."""
    path = tmp_path / "policy.py"
    path.write_text(f"from pathlib import Path as P\n{source}", encoding="utf-8")
    found = runtime_imports(path, "buildlimits", set())
    assert ("filesystem.read_text" in found) == detected, source


@pytest.mark.parametrize(
    ("suffix", "marker"),
    [
        (".build_shell", ".build_shell"),
        ("", "<bare module>"),
    ],
)
def test_qualified_access(tmp_path: Path, suffix: str, marker: str) -> None:
    """Package-qualified access cannot evade the composition allowlist."""
    path = tmp_path / "caller.py"
    path.write_text(
        f"import buildlimits\nmake = buildlimits.supervisor_outcome_setup{suffix}",
        encoding="utf-8",
    )
    assert exception_uses(path, "supervisor_outcome_setup") == {marker}, suffix
