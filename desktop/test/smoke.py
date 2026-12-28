import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gate.cli_worker import scrub_hermetic_env
from gate.self_host_upgrade import check_status_window
from gate.tests.test_status_json import FakeForge, OWNER, _add_rec, assert_valid_status_v1


def fixture(root):
    home = root / "loop-home"
    home.mkdir()
    repos = [f"sample/project-{n}" for n in range(4)]
    config = root / "config.json"
    config.write_text(json.dumps({"forge": "github", "owner": OWNER, "repos": repos}), encoding="utf-8")
    store = root / "store.json"
    forge = FakeForge(store)
    title = '隔离标记 <img src="https://example.invalid/image"> <script>external()</script>'
    for repo in repos:
        for n in range(5):
            issue = forge.create_issue(repo, f"{title} {n}", "隔离正文", OWNER, ["loop"])
            if n == 4:
                forge.update_issue(issue["ref"], state="closed", labels=["loop", "loop:已结束"])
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
        assert_valid_status_v1(status)
        assert len(status["issues"]) == 16
        ok, reasons = check_status_window(cli, repo_root=root, env=env)
        assert ok, reasons
        if "--sample" in sys.argv:
            for n in range(5):
                subprocess.run([electron, "test/sample.cjs", root / str(n)], env=env, check=True, timeout=30)
            sys.exit(0)
        if len(sys.argv) > 2:
            env["SMOKE_OLD_SRC"] = str(Path(sys.argv[2]).resolve())
        checkout = root / "新工程"
        subprocess.run(["git", "init", "--quiet", checkout], check=True)
        subprocess.run(["git", "-C", checkout, "remote", "add", "origin", "https://github.com/sample/new.git"],
                       check=True)
        env["SMOKE_GIT"] = str(Path(shutil.which("git")).parent)
        env["SMOKE_CLI"] = str(cli)
        subprocess.run([electron, "test/smoke.cjs", root], env=env, check=True, timeout=45)
