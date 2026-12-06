"""The fake-kache fixture loaded by path for the tests that drive it.

The fixture is a script the tests run as a subprocess, but its status and
compile helpers are also called in-process. Loading it by path keeps those
calls against the same file the subprocess runs, so a test cannot exercise a
different module from the one the wrapper executes.
"""

import importlib.util
from pathlib import Path

#: The fixture script.
FIXTURE = Path(__file__).parent / "fixtures" / "fake_kache.py"

_SPEC = importlib.util.spec_from_file_location("fake_kache", FIXTURE)
if _SPEC is None or _SPEC.loader is None:
    msg = "the fixture module must be loadable by path"
    raise RuntimeError(msg)
fake_kache = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fake_kache)
