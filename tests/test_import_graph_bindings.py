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
        ("if flag:\n from typing import TYPE_CHECKING as TC\nif TC: import os", True),
        (
            "if flag:\n from typing import TYPE_CHECKING as TC\nelse:\n from typing import TYPE_CHECKING as TC\nif TC: import os",
            False,
        ),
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
        (
            "def decode():\n from pathlib import Path as P\n return P('a').read_text()",
            True,
        ),
        ("def decode():\n import pathlib as p\n return p.Path('a').read_text()", True),
        (
            "def decode():\n from pathlib import Path as P\n P = Decoder\n return P().read_text()",
            False,
        ),
        (
            "def decode():\n if enabled:\n  from pathlib import Path\n  return Path('a').read_text()",
            True,
        ),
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
    ("source", "markers"),
    [
        (
            "import buildlimits\nmake = buildlimits.supervisor_outcome_setup.build_shell",
            {".build_shell"},
        ),
        (
            "import buildlimits\nmake = buildlimits.supervisor_outcome_setup",
            {"<bare module>"},
        ),
        (
            "def create_shell():\n import buildlimits\n return buildlimits.supervisor_outcome_setup.build_shell()",
            {".build_shell"},
        ),
        (
            "def create_shell():\n import buildlimits as bl\n return bl.supervisor_outcome_setup",
            {"<bare module>"},
        ),
        (
            "def create_shell():\n import buildlimits as bl\n bl = fake\n return bl.supervisor_outcome_setup",
            set(),
        ),
        (
            "def create_shell():\n import buildlimits as bl\n make = bl.supervisor_outcome_setup.build_shell\n bl = fake\n return bl.supervisor_outcome_setup",
            {".build_shell"},
        ),
    ],
)
def test_composition_access(tmp_path: Path, source: str, markers: set[str]) -> None:
    """Each access sees the binding in effect at that point in the caller."""
    path = tmp_path / "caller.py"
    path.write_text(source, encoding="utf-8")
    assert exception_uses(path, "supervisor_outcome_setup") == markers, source


@pytest.mark.parametrize(
    ("other", "after", "expected"),
    [
        ("return None", "pass", True),
        ("return None", "bl = P = fake", False),
        ("bl = P = fake", "pass", True),
        ("import unrelated as bl, another as P", "pass", True),
    ],
)
def test_conditional_imports(
    tmp_path: Path, other: str, after: str, *, expected: bool
) -> None:
    """An import on one branch can reach a use after the conditional."""
    path = tmp_path / "policy.py"
    path.write_text(
        f"""def load(enabled):
    if enabled:
        import buildlimits as bl
        from pathlib import Path as P
    else:
        {other}
    {after}
    return bl.supervisor_outcome_setup.build_shell(), P('a').read_text()
""",
        encoding="utf-8",
    )
    assert (
        "filesystem.read_text" in runtime_imports(path, "buildlimits", set())
    ) == expected, f"Path binding after {other!r} and {after!r}"
    assert (
        ".build_shell" in exception_uses(path, "supervisor_outcome_setup")
    ) == expected, f"Package binding after {other!r} and {after!r}"


@pytest.mark.parametrize(
    "suite",
    [
        "try:\n    @\nexcept ImportError:\n    return None",
        "try:\n    load()\nexcept ImportError:\n    @",
        "try:\n    load()\nexcept* ImportError:\n    @",
        "try:\n    load()\nexcept ImportError:\n    return None\nelse:\n    @",
        "try:\n    load()\nfinally:\n    @",
        "with resource():\n    @",
        "for item in items:\n    @",
        "while enabled:\n    @",
        "match key:\n    case 1:\n        @",
    ],
)
@pytest.mark.parametrize(
    "access",
    [
        (
            "import buildlimits as bl",
            "bl.supervisor_outcome_setup.build_shell()",
            ".build_shell",
        ),
        ("from pathlib import Path", "Path('a').read_text()", "filesystem.read_text"),
    ],
)
def test_suite_imports(
    tmp_path: Path, suite: str, access: tuple[str, str, str]
) -> None:
    """A control-flow suite does not create its own lexical scope."""
    path = tmp_path / "policy.py"
    binding, use, marker = access
    body = suite.replace("@", binding).replace("\n", "\n    ")
    path.write_text(f"def run():\n    {body}\n    return {use}\n", encoding="utf-8")
    found = runtime_imports(path, "buildlimits", set())
    found.update(exception_uses(path, "supervisor_outcome_setup"))
    assert marker in found, suite


@pytest.mark.parametrize("target", ["except RuntimeError:", "finally:"])
@pytest.mark.parametrize("nested", [False, True])
def test_interrupted_imports(tmp_path: Path, target: str, *, nested: bool) -> None:
    """An exception before rebinding exposes the original imports."""
    path = tmp_path / "policy.py"
    source = """import buildlimits as bl
from pathlib import Path
prepare()
bl = Path = None"""
    if nested:
        source = "if enabled:\n    " + source.replace("\n", "\n    ")
    body = source.replace("\n", "\n        ")
    path.write_text(
        f"""def run():
    try:
        {body}
    {target}
        bl.supervisor_outcome_setup.build_shell()
        Path('a').read_text()
""",
        encoding="utf-8",
    )
    assert ".build_shell" in exception_uses(path, "supervisor_outcome_setup"), target
    assert "filesystem.read_text" in runtime_imports(path, "buildlimits", set()), target


def test_unhandled_exception_does_not_reach_the_next_statement(tmp_path: Path) -> None:
    """An interrupted path reaches finally but cannot fall through it."""
    path = tmp_path / "policy.py"
    path.write_text(
        """def run():
    try:
        from pathlib import Path
        prepare()
        Path = fake
    finally:
        cleanup()
    return Path('a').read_text()
""",
        encoding="utf-8",
    )
    assert "filesystem.read_text" not in runtime_imports(path, "buildlimits", set()), (
        "only the normal path can reach the shadowed constructor"
    )
