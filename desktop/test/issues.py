import json
import subprocess
import sys
import tempfile
from pathlib import Path

from smoke import FakeForge, fixture, _add_rec
from gate.tests.test_desktop_issue import design
from gate.tests.test_status_json import OWNER, TS
from xxn_lite_loop.schema_core import render_record_comment


def run(root, electron):
    env = fixture(root)
    env["PATH"] = str(Path(sys.executable).parent)
    config = Path(env["LOOP_CONFIG"])
    cfg = json.loads(config.read_text())
    a, b = cfg["repos"][:2]
    cfg["repos"] = [a, b]
    config.write_text(json.dumps(cfg), encoding="utf-8")
    store = Path(env["LOOP_STORE"])
    forge = FakeForge(store)
    ref = a + "#1"
    body = ("# 双仓设计\n\n## 验收标准\n首开唯一词\n" + "跨段阅读\n" * 80
            + "## 测试期望\n![图片](https://example.invalid/a) <script>window.executed=1</script>")
    forge.update_issue(ref, body=body)
    forge.update_issue(b + "#1", body="另一仓的初稿")
    _add_rec(forge, ref, design(body))
    ask = {"v": 1, "at": TS, "stage": "", "kind": "ask", "key": "ask:需求设计:design:v1",
           "by": "调度", "topic": "需求设计", "options": ["同意", "补充"], "refs": ["design:v1"]}
    question = render_record_comment("标题", ask, "是否按原方案继续？<img src=https://example.invalid>")
    comment = forge.add_comment(ref, question, author=OWNER)
    forge.inject_fault("get_issue", match_issue=b + "#2", error="auth")
    original = store.read_bytes()
    forge.update_comment(ref, comment["id"], render_record_comment("标题", ask, "请核对调整后的方案"))
    replacement = store.read_bytes()
    (root / "replacement.json").write_bytes(replacement)
    forge.inject_fault("list_loop_issues", match_key=b, error="auth")
    (root / "partial.json").write_bytes(store.read_bytes())
    store.write_bytes(original)
    subprocess.run([electron, "test/issues.cjs", root], env=env, check=True, timeout=60)
    assert replacement == store.read_bytes()
    assert not any(p.is_file() and "首开唯一词".encode() in p.read_bytes()
                   for p in (root / "loop-home").rglob("*"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="需求阅读 ") as directory:
        run(Path(directory), Path(sys.argv[1]).resolve())
