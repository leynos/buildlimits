"""The knock-on scenario's control: an adapter without the query exemption.

It shows what the exemption prevents, so it changes with the adapter's entry
point and not with how the scenario is staged or measured (issue #115).
"""

import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from systemd_harness import Harness

_CONTROL_SOURCE = """#!{python}
import os
import sys
from pathlib import Path

from buildlimits.adapter import run
from buildlimits.adapter_invocation import Invocation
from buildlimits.toolchain_env import toolchain_environment

argv = sys.argv[1:]
env = toolchain_environment(argv, os.environ, str(Path.cwd()))
sys.exit(run(Invocation(argv, True, env)))
"""


def install_unexempted_adapter(harness: Harness, python: str) -> Path:
    """Write an adapter entry point that admits every probe, as before #31.

    Parameters
    ----------
    harness : Harness
        Supplies the work directory.
    python : str
        Interpreter written into the script's shebang.

    Returns
    -------
    Path
        An executable that sends its argv through compile admission without
        consulting the query exemption.
    """
    script = harness.work / "admit-everything"
    script.write_text(_CONTROL_SOURCE.format(python=python))
    script.chmod(0o755)
    return script
