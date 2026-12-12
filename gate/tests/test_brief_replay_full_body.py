"""Unit tests for 0.4 brief replay returning full persisted body (Issue #111 PR-2b)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "gate" / "checker"), str(REPO_ROOT / "gate" / "scenarios")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import indep_checker  # noqa: E402
from run_scenarios import (  # noqa: E402
    FULL_DESIGN_MD,
    OWNER,
    REPO,
    ROLE_PARTNER,
    ROLE_SCHED,
    Harness,
    _plan_md,
    _receipt_done_md,
    _run_md,
)
from xxn_lite_loop.engine.state import _extract_comment_human_body  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402


class TestBriefReplayFullBody(unittest.TestCase):
    def test_extract_comment_human_body_preserves_html_comments_and_loop_prefixed_body_lines(self) -> None:
        rec = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度",
            "stage": "3.1", "attempt": 1, "refs": [], "at": "2026-06-01T00:00:00Z",
        }
        rich_body = (
            "## 任务说明\n\n"
            "<!-- ordinary html comment -->\n"
            "第一段说明\n\n"
            "**【Loop】正文内的引用标题**\n"
            "**【Loop】另一行不应被删的正文\n\n"
            "<!--\n多行 HTML 注释\n-->\n"
            "示例协议块：`<!-- loop:v1 {\"v\":1} -->` 后继续正文"
        )
        rendered = render_record_comment("测试需求", rec, rich_body)
        self.assertEqual(_extract_comment_human_body(rendered), rich_body.strip())

        # Body starting directly with a `**【Loop】...**` line still round-trips verbatim
        loop_first_body = "**【Loop】正文首行**\n第二行"
        rendered_loop_first = render_record_comment("测试需求", rec, loop_first_body)
        self.assertEqual(_extract_comment_human_body(rendered_loop_first), loop_first_body)

        # Empty body yields empty string
        rendered_empty = render_record_comment("测试需求", rec, "")
        self.assertEqual(_extract_comment_human_body(rendered_empty), "")

        # CRLF line endings round-trip cleanly
        crlf_rendered = rendered.replace("\n", "\r\n")
        self.assertEqual(_extract_comment_human_body(crlf_rendered), rich_body.replace("\n", "\r\n").strip())

        # Plain comment without generated header still strips trailing protocol block
        plain = f"普通正文\n<!-- keep -->\n\n<!-- loop:v1\n{json.dumps(rec, ensure_ascii=False)}\n-->"
        self.assertEqual(_extract_comment_human_body(plain), "普通正文\n<!-- keep -->")

    def test_brief_action_replay_and_manual_dedup_return_exact_persisted_body_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), "brief-replay-full-body")
            design_body = FULL_DESIGN_MD + "\n\n<!-- design note -->\n**【Loop】正文保留标题**\n"
            issue = h.new_issue("简报重放返全文测试", design_body, with_design_record=True)
            stages = [
                (
                    "3.1",
                    "交付 1",
                    ["<!-- task html comment --> 检查项 C1", "**【Loop】任务内保留行**"],
                )
            ]
            h.record(
                "plan",
                issue,
                _plan_md(1, stages, gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
                cwd_role=ROLE_PARTNER,
            )
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)

            # Drain auto-confirm action first, then execute and replay the exact `开会话` action
            while True:
                actions = h.next(issue)["actions"]
                open_act = next((a for a in actions if a["type"] == "开会话"), None)
                if open_act is not None:
                    break
                h.execute_action(actions[0])
            first = h.execute_action(open_act)
            self.assertEqual(first["status"], "新记")
            self.assertFalse(first["dedup"])
            self.assertIn("<!-- task html comment -->", first["brief"])
            self.assertIn("**【Loop】任务内保留行**", first["brief"])

            # Verify first-write stdout `brief` matches the exact persisted comment body
            persisted_comment = next(
                c for c in h.issue_data(issue)["comments"]
                if f'"key":"{first["key"]}"' in str(c.get("body", ""))
            )
            self.assertEqual(first["brief"], _extract_comment_human_body(str(persisted_comment["body"])))

            # Snapshot store & write-log bytes before replay
            store_before = h.store.read_bytes()
            wl_path = h.loop_home / "write-log.jsonl"
            wl_before = wl_path.read_bytes()

            # 1) Replay via `loop brief --action` -> exact persisted `brief`, zero writes
            replay_res = h.cli("brief", "--action", open_act["key"], cwd_role=ROLE_SCHED)
            self.assertEqual(replay_res.returncode, 0, replay_res.stderr)
            replayed = json.loads(replay_res.stdout)
            self.assertEqual(replayed["status"], "已存在")
            self.assertTrue(replayed["dedup"])
            self.assertEqual(replayed["brief"], first["brief"])
            self.assertEqual(h.store.read_bytes(), store_before, "action replay must not mutate forge store")
            self.assertEqual(wl_path.read_bytes(), wl_before, "action replay must not mutate write-log.jsonl")
            indep_checker.check_after_write(
                h.store,
                h.loop_home,
                OWNER,
                ["loop", "brief", "--action", open_act["key"]],
                h.loop_home / "roles" / "调度",
                {"rc": replay_res.returncode, "stdout": replay_res.stdout, "log_delta": []},
                step="pr2b-brief-action-replay",
                features=("claim", "no_workdir", "wakeup"),
            )

            # 2) Replay via manual `loop brief --issue ... --stage 3.1 --attempt 1` -> exact persisted `brief`, zero writes
            manual_res = h.cli("brief", "--issue", issue, "--stage", "3.1", "--attempt", "1", cwd_role=ROLE_SCHED)
            self.assertEqual(manual_res.returncode, 0, manual_res.stderr)
            manual_replayed = json.loads(manual_res.stdout)
            self.assertEqual(manual_replayed["status"], "已存在")
            self.assertTrue(manual_replayed["dedup"])
            self.assertEqual(manual_replayed["brief"], first["brief"])
            self.assertEqual(h.store.read_bytes(), store_before, "manual replay must not mutate forge store")
            self.assertEqual(wl_path.read_bytes(), wl_before, "manual replay must not mutate write-log.jsonl")

    def test_unverified_stop_rework_brief_and_replay_match_without_closed_pr_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td), "brief-replay-unverified-rework")
            h.forge.data["host_unavailable"] = True
            h.forge.save()
            issue = h.new_issue("无宿主重做简报一致性", FULL_DESIGN_MD, with_design_record=True)
            stages = [("3.1", "交付 1", ["<!-- keep-me --> C1"])]
            h.record(
                "plan",
                issue,
                _plan_md(1, stages, gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
                cwd_role=ROLE_PARTNER,
            )
            h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)

            first = h.drain_auto_open(issue)
            old_pr = h.ensure_pr(issue, "3.1#1", head="a" * 40)
            h.set_pr_state(issue, "3.1#1", head_branch=first["branch"])
            h.submit_receipt(first["fq_key"], _receipt_done_md(), workdir=first["workdir"], auto_stop=False)
            h.stop_delivered(first["fq_key"])
            h.set_pr_state(issue, "3.1#1", head="b" * 40)
            merge_act, = h.next(issue)["actions"]
            h.execute_action(merge_act)

            open_act2 = next(a for a in h.next(issue)["actions"] if a["type"] == "开会话")
            second = h.execute_action(open_act2)
            self.assertEqual([c["pr"] for c in (second.get("closed_obsolete_prs") or [])], [old_pr["pr"]])
            self.assertNotIn("已关闭旧 PR", second["brief"])
            self.assertIn("<!-- keep-me -->", second["brief"])

            store_before = h.store.read_bytes()
            wl_path = h.loop_home / "write-log.jsonl"
            wl_before = wl_path.read_bytes()

            replay2 = json.loads(h.cli("brief", "--action", open_act2["key"], cwd_role=ROLE_SCHED).stdout)
            self.assertEqual(replay2["status"], "已存在")
            self.assertEqual(replay2["brief"], second["brief"])
            self.assertEqual(h.store.read_bytes(), store_before)
            self.assertEqual(wl_path.read_bytes(), wl_before)


if __name__ == "__main__":
    unittest.main()
