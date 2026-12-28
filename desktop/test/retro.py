import json
import subprocess
import sys
import tempfile
from pathlib import Path

from smoke import fixture
from gate.tests.test_desktop_retro import examples
from gate.tests.test_status_json import TS


def run(root, electron):
    env = fixture(root)
    env["PATH"] = str(Path(sys.executable).parent)
    state = root / "loop-home" / "state"
    state.mkdir(exist_ok=True)
    a, b, c, d = json.loads(Path(env["LOOP_CONFIG"]).read_text())["repos"]
    plan, _ = examples(state, a, b)
    marks = {repo: dict(high_water_issue=n, pending_issues=low, updated_at=TS)
             for repo, n, low in [(a, 6, [5]), (b, 4, []), (c, 5, [])]}
    (state / "retro-watermark.json").write_text(json.dumps(marks), encoding="utf-8")
    notes = "- 全局哨兵 <script>window.executed=1</script> ![图](https://example.invalid/pixel)\n"
    notes += "".join(f"- 关联记录{i} {repo}#1\n" for i, repo in enumerate([a, b, c, d]))
    (state / "retro-notes.md").write_text(notes, encoding="utf-8")
    plan["items"][0]["proposal"] = "新版观察"
    (root / "updated.json").write_text(json.dumps(plan), encoding="utf-8")
    store = Path(env["LOOP_STORE"])
    def snapshot():
        return {p.name: p.read_bytes() for p in [*state.iterdir(), store] if p.is_file()}
    original = snapshot()
    subprocess.run([electron, "test/retro.cjs", root], check=True, env=env, timeout=75)
    original["retro-report.json"] = (root / "updated.json").read_bytes()
    assert original == snapshot()
    assert not any(p.is_file() and "全局哨兵".encode() in p.read_bytes()
                   for p in (root / "profile").rglob("*"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="复盘 验证 ") as directory:
        run(Path(directory), Path(sys.argv[1]).resolve())
