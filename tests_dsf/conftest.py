"""The daemon against the real dsf-python, not the stand-ins in tests/.

tests/ replaces dsf-python with fakes, so it cannot see the library change under the daemon:
dsf-python 3.7.0.post1's enum renames and the "v12" -> v_12 property name went unnoticed there.
This suite imports vigil-daemon.py with whatever dsf-python is installed (CI: 3.6.0, 3.7.0b1 and
3.7.0.post1) and runs its library paths for real.

Run it in its own pytest process (CI job "dsf-python", scripts/ci-local.sh dsf), never together
with tests/: the daemon's patch block changes dsf-python's classes for the whole process, and the
fakes in tests/ put dsf modules into sys.modules that would then mix with the real ones.
"""

import importlib.util
import os

import pytest

DAEMON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dsf", "vigil-daemon.py")


def pytest_configure(config):
    """dsf-python 3.7.0.post1 warns on the old enum member names (dsf.utils.DeprecatedWarning, a
    UserWarning: Python prints it on stderr, and DSF shows that as "Error: [Vigil]: ..."). A daemon
    path that still uses an old name fails here. 3.6.0 and 3.7.0b1 have no such warning."""
    try:
        from dsf.utils import DeprecatedWarning  # noqa: F401
    except ImportError:
        return
    config.addinivalue_line("filterwarnings", "error::dsf.utils.DeprecatedWarning")


@pytest.fixture(scope="session")
def daemon():
    """vigil-daemon.py imported once, with its patches applied to the installed dsf-python."""
    # dsf.connections, not dsf: the plugin's own dsf/ directory imports as a namespace package "dsf"
    pytest.importorskip("dsf.connections", reason="dsf-python is not installed (pip install dsf-python==<version>)")
    spec = importlib.util.spec_from_file_location("vigil_daemon", DAEMON)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
