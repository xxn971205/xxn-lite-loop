import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gate.cli_worker import scrub_hermetic_env
from gate.tests.test_status_json import FakeForge, OWNER, _add_rec


def fixture(root):
    home = root / "loop-home"
    home.mkdir()
    repos = [f"sample/project-{n}" for n in range(4)]
    config = root / "config.json"
    config.write_text(json.dumps({"owner": OWNER, "repos": repos}), encoding="utf-8")
    store = root / "store.json"
    forge = FakeForge(store)
    title = '隔离标记 <img src="https://example.invalid/image"> <script>external()</script>'
    for repo in repos:
        for n in range(5):
            issue = forge.create_issue(repo, f"{title} {n}", "隔离正文", OWNER, ["loop"])
            _add_rec(forge, issue["ref"], {
                "kind": "intake", "key": "intake", "by": "搭档", "owner": OWNER,
                "source": "用户", "repos": [repo],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            })
    env = scrub_hermetic_env(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    env.update(XXN_LOOP_HOME=str(home), LOOP_CONFIG=str(config), LOOP_STORE=str(store),
               HOME=str(root), USERPROFILE=str(root), PYTHONUTF8="1")
    return env


if __name__ == "__main__":
    electron = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="工作台 测试 ") as temp:
        root = Path(temp)
        env = fixture(root)
        cli = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
        env["PATH"] = str(cli.parent)
        status = json.loads(subprocess.check_output([cli, "status", "--json"], env=env, cwd=root))
        assert len(status["issues"]) == 20
        env["SMOKE_CLI"] = str(cli)
        subprocess.run([electron, "test/smoke.cjs", root], env=env, check=True, timeout=45)
