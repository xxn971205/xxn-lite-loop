"""Exercise the production window and local CLI in a disposable workspace."""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from smoke import FakeForge, _add_rec, fixture
from gate.tests.test_status_json import _brief_rec, _design_rec, _plan_rec, _run_rec
from gate.tests.test_two_tier_concurrency import CONFIRM


def run(root, electron):
    env = fixture(root)
    env["PATH"] = str(Path(sys.executable).parent)
    home = Path(env["XXN_LOOP_HOME"])
    config = Path(env["LOOP_CONFIG"])
    settings = json.loads(config.read_text())
    a, b, c, d = settings["repos"]
    settings["groups"] = {"Front": [a], "Back": [b]}
    config.write_text(json.dumps(settings), encoding="utf-8")
    prefs = home / "preferences.yaml"
    prefs.write_text("""concurrency:
  max_mainline_sessions: 3
  max_group_mainline_sessions: 1
models:
  delivery:
    - model: cedar
    - model: maple
""", encoding="utf-8")
    original = prefs.read_bytes()
    forge = FakeForge(env["LOOP_STORE"])
    toggle = {"kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "chat"}
    follow = _brief_rec("跟进", session="跟进", refs=["follow:开始:1"])
    for repo, extra in [(a, [dict(_brief_rec("3.1"), repos=[a, b]), toggle, follow]),
                        (b, []), (c, [toggle, follow]), (d, [])]:
        for rec in [_design_rec(1), _plan_rec(tier="实证"), _run_rec(), CONFIRM, *extra]:
            _add_rec(forge, repo + "#1", rec)
    sessions = {f"{repo}#1:brief:{unit}#1": {"state": "running"}
                for repo in [a, c] for unit in ["3.1", "跟进"]}
    sessions["outside/project#1:brief:3.1#1"] = {"state": "running"}
    (home / "host-sessions.json").write_text(json.dumps({
        "v": 1, "trusted": True, "updated_at": datetime.now(timezone.utc).isoformat(), "sessions": sessions,
    }), encoding="utf-8")
    subprocess.run([electron, "test/observe.cjs", root], env=env, check=True, timeout=45)
    assert prefs.read_bytes() == original
    assert not (home / "state/patrol-prescreen-state.json").exists()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="运行与巡检 ") as directory:
        run(Path(directory), Path(sys.argv[1]).resolve())
