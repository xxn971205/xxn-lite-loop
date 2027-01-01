"""Compare the production desktop entry against the same isolated CLI ledger."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from smoke import FakeForge, fixture
from xxn_lite_loop.schema import parse_comment_record, render_record_comment
from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD, REPO, ROLE_PARTNER, Harness, InProcessCliRunner, _receipt_done_md, _receipt_stuck_md, _run_md,
)
from gate.tests.fs_fixtures import write_bytes_exact
from gate.tests.verification_fixtures import EXTRA, FIXTURE, STAGES, VerificationFixture, plan, report, workdir


def multi_repo(root, case):
    sub = "org/child"
    h = case.h = Harness(root, "multi", cli_worker=InProcessCliRunner())
    h.update_config(repos=[REPO, sub], baseline_anchors={REPO: "a" * 40, sub: "a" * 40})
    design = FULL_DESIGN_MD.replace(f"- 主仓：{REPO}", f"- 主仓：{REPO}\n- 参与仓：{sub}")
    case.issue = h.new_issue("跨仓复验", f"---\nrepos: [{REPO}, {sub}]\n---\n{design}")
    h.record_design(case.issue, design)
    case.replan(STAGES, version=1)
    h.record("run", case.issue, _run_md("on"), cwd_role=ROLE_PARTNER)
    case.land(case.open())
    case.submit(case.open(), _receipt_done_md("通过"))
    draft = plan(EXTRA).replace('id: "3.2"', f'id: "3.2"\n    repo: {sub}')
    h.record("plan", case.issue, draft, cwd_role=ROLE_PARTNER)
    child = case.open()
    h.forge.reload()
    h.forge.set_pr(case.issue, "3.2#1", pr_id="PR #3.2#1", repo=sub, head="b" * 40,
                   head_branch=child["branch"], base_branch=child["baseline_branch"], required_ci={"build": "pass"})
    tip = case.land(child, FIXTURE)
    baseline = case.preview()["current"]["items"][0]["baseline"]
    checks = {k: "复用|receipt:4#1|业务不变" for k in ("TE-1", "TE-2")}
    checks["CHANGE-1"] = f"实跑|{baseline}|核对 {tip} 夹具通过"
    case.submit(case.open(), report(_receipt_done_md("通过"), checks))
    return case.preview()["current"]


def run(root, electron, old_src=None):
    env = fixture(root)
    env["PATH"] = str(Path(sys.executable).parent)
    if old_src:
        env["OLD_SRC"] = str(Path(old_src).resolve())
    case = VerificationFixture()
    try:
        case.start()
        h = case.h
        h.update_config(repos=[REPO, "org/child"])
        h.new_issue("同号未规划", "尚未录入设计", repo="org/child")
        env.update(LOOP_CONFIG=str(h.config), LOOP_STORE=str(h.store))
        draft = plan()
        expected = case.preview(draft)
        write_bytes_exact(root / "draft.md", draft.encode("utf-8"))
        original = h.store.read_bytes()
        for fault in ("auth", "network"):
            FakeForge(h.store).inject_fault("get_issue", match_issue=case.issue, error=fault)
            (root / f"{fault}.json").write_bytes(h.store.read_bytes())
            h.store.write_bytes(original)
        legacy = FakeForge(h.store)
        for comment in legacy.get_issue(case.issue)["comments"]:
            record = parse_comment_record(comment)
            if record and record["key"] == "brief:4#1":
                record.pop("verification")
                record["done_when"] = ["验收通过"]
            elif record and record["key"] == "receipt:4#1":
                record["checks"] = [r for r in record["checks"] if r["id"] == "C1"]
            else:
                continue
            legacy.update_comment(case.issue, comment["id"], render_record_comment("旧验收", record, "总体验收通过"))
        (root / "legacy.json").write_bytes(h.store.read_bytes())
        h.store.write_bytes(original)
        case.replan()
        tip = case.land(case.open(), "TE-1|调整导出断言")
        expected["after"] = case.preview()["current"]
        (root / "after.json").write_bytes(h.store.read_bytes())
        case.submit(case.open(), report(_receipt_done_md("通过"), {
            "TE-1": f"实跑|{tip}|导出成功", "TE-2": f"扩验|核对依赖|{tip}|脱敏成功"}))
        (root / "expanded.json").write_bytes(h.store.read_bytes())
        case.start()
        case.replan(STAGES, ["4"])
        case.submit(case.open(), _receipt_stuck_md())
        ruling = case.open()
        case.h.submit_ruling(ruling["fq_key"], "---\noutcome: 放行\ninstructions: 本轮限域放行\n---\n已核对范围",
                             workdir=workdir(ruling))
        (root / "authorized.json").write_bytes(case.h.store.read_bytes())
        expected["multi"] = multi_repo(root / "cross", case)
        (root / "multi.json").write_bytes(case.h.store.read_bytes())
        (root / "sitecustomize.py").write_text(
            "import sys,time\nif '--plan-stdin' in sys.argv: time.sleep(0.6)\n", encoding="utf-8")
        env["PYTHONPATH"] = str(root)
        (root / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
        h.store.write_bytes(original)
        config = h.config.read_bytes()
        subprocess.run([electron, "test/verification.cjs", root], env=env, check=True, timeout=150)
        assert h.store.read_bytes() == original and h.config.read_bytes() == config
    finally:
        case.doCleanups()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="复验试算 ") as directory:
        run(Path(directory), Path(sys.argv[1]).resolve(), *sys.argv[2:])
