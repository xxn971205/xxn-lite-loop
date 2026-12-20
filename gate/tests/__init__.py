"""Isolate direct unittest runs before importing individual test modules."""

import atexit
import os
import sys
import tempfile

from .hermetic_env import isolated_environment

if getattr(sys.modules["__main__"].__spec__, "name", None) == "unittest.__main__" and "_home" not in globals():
    from gate.unit_runner import resolve_uv_cache_dir, resolve_uv_python_install_dir

    _home = tempfile.TemporaryDirectory()
    atexit.register(_home.cleanup)
    _env = isolated_environment(_home.name)
    if cache := resolve_uv_cache_dir(os.environ):
        _env["UV_CACHE_DIR"] = cache
    if python_dir := resolve_uv_python_install_dir(os.environ):
        _env["UV_PYTHON_INSTALL_DIR"] = python_dir
    os.environ.clear()
    os.environ.update(_env)
