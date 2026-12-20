"""Isolate direct unittest runs before importing individual test modules."""

import atexit
import os
import sys
import tempfile

from .hermetic_env import isolated_environment

if getattr(sys.modules["__main__"].__spec__, "name", None) == "unittest.__main__" and "_home" not in globals():
    _home = tempfile.TemporaryDirectory()
    atexit.register(_home.cleanup)
    _env = isolated_environment(_home.name)
    os.environ.clear()
    os.environ.update(_env)
