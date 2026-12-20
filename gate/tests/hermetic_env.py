"""Module fixture for direct unittest runs outside the gate runner."""

import os
import tempfile
import unittest
from unittest import mock

from gate.cli_worker import scrub_hermetic_env


def isolated_environment(home: str) -> dict[str, str]:
    env = scrub_hermetic_env(os.environ)
    env.update(HOME=home, USERPROFILE=home, XXN_LOOP_HOME=os.path.join(home, ".xxn-loop"))
    return env


def isolate_loop_environment() -> None:
    home = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    env = isolated_environment(home)
    unittest.enterModuleContext(mock.patch.dict(os.environ, env, clear=True))
