"""Unit & end-to-end tests for S-2:
- TE-5: review.blocking_items 3-element hard validation (offline CLI & online loop receipt)
        and carry-over rework (attempt >= 2) scope_origin lock + 4 new-lineage exemptions.
- TE-6: R1 explicit author appeal channel (round=1 status=卡住 reason=争议) -> full-authority ruling 放行 -> direct merge.
- TE-7: 51 curated historical blocking items from #168 (14), #175 (10), #183 (27) offline regression
        (34/34 recall, 0/17 false-positive rate; R2 12/12 over-defense blocked, 5/5 real misses passed)
        and lossless legacy ledger replay of #168/#175/#183 without `blocking_items`.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker import indep_checker as checker  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.design_validate import (  # noqa: E402
    ValidationError,
    check_no_host_call_table,
    compute_design_hashes,
)
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    _attempt_done_order,
    build_issue_status,
    default_work_branch,
    evaluate_issue,
    fold_issue,
    is_carry_over_rework_attempt,
    is_unit_done,
    loop_next,
    ruling_policy_for_unit,
)
from xxn_lite_loop.engine.render import render_brief_body  # noqa: E402
from xxn_lite_loop.receipt_bundle import verify_landed_review_timestamps
from xxn_lite_loop.messages import load_template, validate_receipt_markdown  # noqa: E402
from xxn_lite_loop.schema import (  # noqa: E402
    RESTRICTED_REVIEW_SCOPE_ORIGINS,
    REVIEW_BLOCKING_ANCHOR_RE,
    VALID_REVIEW_SCOPE_ORIGINS,
    VALID_REVIEW_TRIGGER_SURFACES,
    parse_comment_record,
    render_record_comment,
    validate_record,
    validate_record_core_schema,
    validate_review_blocking_items,
)
from xxn_lite_loop.store import FakeForge, now_iso  # noqa: E402

OWNER = "alice"
REPO = "org/app"

BASE_DESIGN_V1 = """# 引擎改造需求

## 需求目标
完成审稿 3 要素硬校验与 R1 申诉闭环。

## 范围
### 做
- 校验 blocking_items 三要素与限域锁。
### 不做
- 不修改独立检查器。

## 验收标准
- AC-1 合法阻塞项可落盘。
- AC-2 违规阻塞项 Stage A 拒收。

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 合法提交 | 交合法三要素 | rc=0 | 单测 | AC-1 |
| TE-2 | 非法拦截 | 交非法三要素 | rc=1 | 单测 | AC-2 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 交付 3.1 | C1 通过 | org/app |
"""

BASE_DESIGN_V2_TE_ONLY = BASE_DESIGN_V1.replace(
    "| TE-2 | 非法拦截 | 交非法三要素 | rc=1 | 单测 | AC-2 |",
    "| TE-2 | 非法拦截增强 | 交非法三要素与限域锁 | rc=1 | 单测 | AC-2 |",
)


def _valid_item(
    *,
    anchor: str = "AC-1",
    trigger_surface: str = "public_cli_or_api",
    scope_origin: str = "r1_initial",
    summary: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "anchor": anchor,
        "trigger_surface": trigger_surface,
        "scope_origin": scope_origin,
    }
    if summary is not None:
        item["summary"] = summary
    return item


def _run_cli(
    argv: list[str],
    *,
    cwd: Path,
    home: Path,
    store_path: Path | None = None,
    config_path: Path | None = None,
) -> tuple[int, str, str]:
    full_argv: list[str] = []
    if store_path is not None and config_path is not None:
        full_argv += ["--forge", "fake", "--store", str(store_path), "--config", str(config_path)]
    full_argv.extend(argv)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    old_cwd = os.getcwd()
    env_keys = (
        "XXN_LOOP_HOME",
        "XXN_LOOP_CONFIG",
        "XXN_LOOP_PATROL_PRESCREEN_CMD",
        "XXN_LOOP_HOST_SESSIONS",
        "LOOP_HOME",
    )
    old_env = {k: os.environ.get(k) for k in env_keys}
    try:
        os.chdir(str(cwd))
        for k in env_keys:
            os.environ.pop(k, None)
        os.environ["XXN_LOOP_HOME"] = str(home)
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                rc = loop_mod.main(full_argv)
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else 1
        return rc, out_buf.getvalue(), err_buf.getvalue()
    finally:
        os.chdir(old_cwd)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _write_log_count(home: Path) -> int:
    wl = home / "write-log.jsonl"
    if not wl.is_file():
        return 0
    return len([ln for ln in wl.read_text(encoding="utf-8").splitlines() if ln.strip()])


def _build_write_result(
    forge: FakeForge,
    issue_ref: str,
    *,
    pre_cids: set[int],
    rc: int,
    stdout: str,
    stderr: str = "",
) -> dict[str, Any]:
    written_records: list[dict[str, Any]] = []
    for comment in forge.get_issue(issue_ref).get("comments", []):
        cid = comment.get("id")
        if cid in pre_cids:
            continue
        parsed = parse_comment_record(comment)
        if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
            continue
        written_records.append(
            {
                "issue": issue_ref,
                "comment_id": cid,
                "author": comment.get("author"),
                "record": parsed if isinstance(parsed, dict) else None,
            }
        )
    return {
        "rc": rc,
        "stdout": stdout,
        "stderr": stderr,
        "written_records": written_records,
        "body_changed": False,
    }


def _seed_stage31_env(
    root: Path,
    *,
    review_limit: int | None = 2,
    confirm_merge: str = "关",
    attempt: int = 1,
    rework_mode: str = "carry_over",
) -> tuple[FakeForge, Path, Path, Path, dict[str, Any], str, str, Path, Path]:
    """Create a FakeForge environment with 3.1#1 or 3.1#2 open & ready for receipt submission.

    `rework_mode` (used when `attempt == 2`):
      - `"carry_over"`: ruling 返工 on same branch `-r1` and same design:v1
      - `"design_change"`: design:v2 (TE-only change) confirmed -> 3.1#1 invalidated -> 3.1#2 opened on `-r1`
      - `"reset"`: ask/confirm with `reset: true` -> 3.1#2 opened on `-r2`
      - `"redo"`: plan:v2 with `redo: ["3.1"]` -> 3.1#2 opened on `-r2`
      - `"unverified_stop"`: stopped `3.1#1` with `host_verified: false` -> 3.1#2 opened on `-r2`
    """
    home = root / "home"
    sched_dir = home / "roles" / "调度"
    partner_dir = home / "roles" / "搭档"
    sched_dir.mkdir(parents=True, exist_ok=True)
    partner_dir.mkdir(parents=True, exist_ok=True)

    store_path = root / "forge.json"
    config_path = root / "config.json"
    cfg: dict[str, Any] = {"owner": OWNER, "repos": [REPO], "models": {}}
    config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    forge = FakeForge(store_path)
    issue = forge.create_issue(REPO, "单3B测试", BASE_DESIGN_V1, OWNER, ["loop"])
    ref = issue["ref"]
    full_h1, d_h1, t_h1 = compute_design_hashes(BASE_DESIGN_V1)

    def _add(rec: dict[str, Any], body: str = "ok") -> int:
        full = {"v": 1, "at": now_iso(), "refs": [], "stage": "", **rec}
        c = forge.add_comment(ref, OWNER, render_record_comment("单3B测试", full, body))
        return int(c["id"])

    _add({
        "kind": "intake",
        "key": "intake",
        "by": "搭档",
        "owner": OWNER,
        "source": "用户",
        "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "正文", "测试期望": "正文", "阶段拆分": "正文"},
    })
    _add({
        "kind": "design",
        "key": "design:v1",
        "by": "搭档",
        "version": 1,
        "hash": full_h1,
        "design_hash": d_h1,
        "te_hash": t_h1,
        "origin": "design.md",
        "missing": [],
    })
    plan_rec: dict[str, Any] = {
        "kind": "plan",
        "key": "plan:v1",
        "by": "搭档",
        "version": 1,
        "tier": "定型",
        "stages": [{"id": "3.1", "name": "交付 3.1", "task": "实现校验", "done_when": ["C1: 门禁通过"]}],
        "gates": {"进入阶段交付": "自动"},
        "confirm": {"需求设计": "关", "确认开工": "关", "合并进基线": confirm_merge},
        "retro": False,
    }
    if review_limit is not None:
        plan_rec["review_limit"] = review_limit
    _add(plan_rec)
    _add({"kind": "run", "key": "run:on:1", "by": "搭档", "state": "on"})
    _add({
        "kind": "confirm",
        "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1",
        "by": "偏好",
        "stage": "3.1",
        "attempt": 1,
        "decision": "同意",
    })

    branch_r1 = default_work_branch(forge.get_issue(ref), "3.1", 1)
    branch_r2 = default_work_branch(forge.get_issue(ref), "3.1", 2)
    wd_r1 = home / "work" / "org+app-1" / "3.1#1" / "org+app"
    wd_r1.mkdir(parents=True, exist_ok=True)
    _add(
        {
            "kind": "brief",
            "key": "brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "title": "单3B测试·交付 3.1",
            "session": "阶段",
            "done_when": [{"id": "C1", "desc": "门禁通过"}],
            "branch": branch_r1,
            "workdir": str(wd_r1),
        },
        body=f"设计版本 v1 (hash={full_h1}, design_hash={d_h1}, te_hash={t_h1})",
    )
    sha1 = "1" * 40
    forge.set_pr(
        ref,
        "3.1#1",
        pr_id=f"{REPO}#101",
        head=sha1,
        repo=REPO,
        branch=branch_r1,
        base_branch="loop/org+app-1-main",
        state="open",
        ci="pass",
    )

    def _adopt() -> None:
        rc_ad, out_ad, err_ad = _run_cli(
            ["sync", "--adopt-log", "--issue", ref],
            cwd=partner_dir,
            home=home,
            store_path=store_path,
            config_path=config_path,
        )
        assert rc_ad == 0, f"adopt-log failed: {out_ad}\n{err_ad}"
        forge.reload()

    if attempt == 1:
        _adopt()
        return forge, home, store_path, config_path, cfg, ref, f"{ref}:brief:3.1#1", wd_r1, sched_dir

    # Attempt == 2 transitions
    target_branch = branch_r1
    target_design_line = f"设计版本 v1 (hash={full_h1}, design_hash={d_h1}, te_hash={t_h1})"

    if rework_mode == "carry_over":
        _add({
            "kind": "review",
            "key": "review:3.1#1-r1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "round": 1,
            "pass": False,
            "blocking": 1,
            "blocking_items": [_valid_item(anchor="AC-1", scope_origin="r1_initial")],
        })
        _add({
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "status": "卡住",
            "reason": "卡住",
            "checks": [{"id": "C1", "ok": False, "evidence": "首轮阻塞"}],
            "delivery_pr": {"pr": f"{REPO}#101", "head": sha1},
        }, body="首轮阻塞申请返工")
        _add({
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "brief": "brief:3.1#1",
            "refs": ["brief:3.1#1", "receipt:3.1#1"],
            "reason": "已交回",
        })
        _add({
            "kind": "brief",
            "key": "brief:裁决:receipt:3.1#1#1",
            "by": "调度",
            "stage": "裁决:receipt:3.1#1",
            "attempt": 1,
            "refs": ["receipt:3.1#1"],
            "title": "裁决·单3B测试",
            "session": "裁决",
            "done_when": ["给出裁决"],
        })
        _add({
            "kind": "ruling",
            "key": "ruling:裁决:receipt:3.1#1#1",
            "by": "裁决",
            "stage": "裁决:receipt:3.1#1",
            "attempt": 1,
            "refs": ["brief:裁决:receipt:3.1#1#1"],
            "outcome": "返工",
            "instructions": "按首轮阻塞项修复",
        })
        _add({
            "kind": "stopped",
            "key": "stopped:brief:裁决:receipt:3.1#1#1",
            "by": "调度",
            "stage": "裁决:receipt:3.1#1",
            "attempt": 1,
            "brief": "brief:裁决:receipt:3.1#1#1",
            "refs": ["brief:裁决:receipt:3.1#1#1", "ruling:裁决:receipt:3.1#1#1"],
            "reason": "已交回",
        })
    elif rework_mode == "design_change":
        full_h2, d_h2, t_h2 = compute_design_hashes(BASE_DESIGN_V2_TE_ONLY)
        forge.update_issue(ref, body=BASE_DESIGN_V2_TE_ONLY)
        _add({
            "kind": "design",
            "key": "design:v2",
            "by": "搭档",
            "version": 2,
            "hash": full_h2,
            "design_hash": d_h2,
            "te_hash": t_h2,
            "origin": "design.md",
            "missing": [],
        })
        _add({
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "brief": "brief:3.1#1",
            "refs": ["brief:3.1#1", "design:v2"],
            "reason": "设计变更作废旧尝试",
        })
        _add({
            "kind": "confirm",
            "key": "confirm:自动:需求设计:design:v2",
            "by": "偏好",
            "stage": "",
            "refs": ["design:v2"],
            "decision": "同意",
        })
        target_design_line = f"设计版本 v2 (hash={full_h2}, design_hash={d_h2}, te_hash={t_h2})"
    elif rework_mode == "reset":
        _add({
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "delivery_pr": {"pr": f"{REPO}#101", "head": sha1},
        })
        _add({
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "brief": "brief:3.1#1",
            "refs": ["brief:3.1#1", "receipt:3.1#1"],
            "reason": "已交回",
        })
        _add({
            "kind": "ask",
            "key": "ask:合并进基线:3.1#1:aaaaaaaa:11111111",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "topic": "合并进基线",
            "options": [],
            "refs": ["receipt:3.1#1"],
        })
        _add({
            "kind": "confirm",
            "key": "confirm:ask:合并进基线:3.1#1:aaaaaaaa:11111111",
            "by": "用户",
            "stage": "3.1",
            "attempt": 1,
            "decision": "拒绝",
            "reset": True,
            "refs": ["ask:合并进基线:3.1#1:aaaaaaaa:11111111"],
        })
        target_branch = branch_r2
    elif rework_mode == "redo":
        _add({
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "brief": "brief:3.1#1",
            "refs": ["brief:3.1#1"],
            "reason": "redo重做",
        })
        plan_v2 = dict(plan_rec, key="plan:v2", version=2, redo=["3.1"])
        _add(plan_v2)
        target_branch = branch_r2
    elif rework_mode == "unverified_stop":
        _add({
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "brief": "brief:3.1#1",
            "refs": ["brief:3.1#1"],
            "reason": "宿主失联",
            "host_verified": False,
        })
        target_branch = branch_r2
    else:
        raise ValueError(f"unknown rework_mode: {rework_mode}")

    wd_r2 = home / "work" / "org+app-1" / "3.1#2" / "org+app"
    wd_r2.mkdir(parents=True, exist_ok=True)
    _add(
        {
            "kind": "brief",
            "key": "brief:3.1#2",
            "by": "调度",
            "stage": "3.1",
            "attempt": 2,
            "title": "单3B测试·交付 3.1·第 2 次",
            "session": "阶段",
            "done_when": [{"id": "C1", "desc": "门禁通过"}],
            "branch": target_branch,
            "workdir": str(wd_r2),
        },
        body=target_design_line,
    )
    sha2 = "2" * 40
    forge.set_pr(
        ref,
        "3.1#2",
        pr_id=f"{REPO}#102" if target_branch == branch_r2 else f"{REPO}#101",
        head=sha2,
        repo=REPO,
        branch=target_branch,
        base_branch="loop/org+app-1-main",
        state="open",
        ci="pass",
    )
    _adopt()
    return forge, home, store_path, config_path, cfg, ref, f"{ref}:brief:3.1#2", wd_r2, sched_dir


def _receipt_md(
    *,
    status: str = "完成",
    reviews: list[dict[str, Any]] | None = None,
    reason: str | None = None,
    body: str = "交付变更与验证输出。",
) -> str:
    lines = ["---", f"status: {status}"]
    if reason:
        lines.append(f"reason: {reason}")
    ok_val = "true" if status == "完成" else "false"
    lines.append(f'checks: [{{id: "C1", ok: {ok_val}, evidence: "fast gate ok"}}]')
    if reviews is not None:
        lines.append(f"reviews: {json.dumps(reviews, ensure_ascii=False)}")
    lines += ["---", body]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class CuratedBlockingSample:
    issue_number: int
    comment_id: int
    review_key: str
    item_index: int
    attempt: int
    round_num: int
    carry_over_rework: bool
    ground_truth_valid: bool
    blocking_item: dict[str, Any]
    note: str


# All 51 historical blocking items across #168 (14), #175 (10), #183 (27):
# - 34 valid blocking items (8 + 9 + 17) -> MUST PASS (34/34 = 100% recall)
# - 17 over-defense false positives (6 + 1 + 10; 12 in R2, 5 in R1) -> MUST BE REJECTED (0/17 = 0% FP)
CURATED_51_SAMPLES: tuple[CuratedBlockingSample, ...] = (
    # ==================== #168 (7 reviews, 14 items: 8 valid, 6 FP) ====================
    CuratedBlockingSample(
        168, 7708778753, "review:3.1#1-r1", 1, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "yaml_frontmatter 行内撇号误判引号"},
        "#168 3.1#1-r1[1] real parser bug",
    ),
    CuratedBlockingSample(
        168, 7708778753, "review:3.1#1-r1", 2, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "yaml_frontmatter 单引号反斜杠语义不一致"},
        "#168 3.1#1-r1[2] real parser bug",
    ),
    CuratedBlockingSample(
        168, 7708779280, "review:3.1#1-r2", 1, 1, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "out_of_subset_yaml", "scope_origin": "r1_initial",
         "summary": "models.delivery 填极简 YAML 子集外 [model: m1]/[1.5]"},
        "#168 3.1#1-r2[1] R2 over-defense out-of-subset YAML",
    ),
    CuratedBlockingSample(
        168, 7711152605, "review:3.2#1-r1", 1, 1, 1, False, True,
        {"anchor": "AC-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "indep_checker 在显式传入缺 models 的 config={} 时放行非空模型"},
        "#168 3.2#1-r1[1] real checker contract bug",
    ),
    CuratedBlockingSample(
        168, 7712038385, "review:3.3#1-r1", 1, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "external_untrusted_payload", "scope_origin": "r1_initial",
         "summary": "close.by 为非字符串抛 TypeError 且 parse_strict_json 未捕 RecursionError"},
        "#168 3.3#1-r1[1] real input handling bug",
    ),
    CuratedBlockingSample(
        168, 7712038385, "review:3.3#1-r1", 2, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "external_untrusted_payload", "scope_origin": "r1_initial",
         "summary": "标头降级识别用原始子串漏 Unicode 转义键且误判 scope=waiver"},
        "#168 3.3#1-r1[2] real parser contract bug",
    ),
    CuratedBlockingSample(
        168, 7712038980, "review:3.3#1-r2", 1, 1, 2, False, True,
        {"anchor": "HR-2", "trigger_surface": "external_untrusted_payload", "scope_origin": "normal_entry_contract_miss",
         "summary": "最新撤销评论漏写冒号被键名正则跳过致回退旧豁免"},
        "#168 3.3#1-r2[1] R2 real contract miss",
    ),
    CuratedBlockingSample(
        168, 7712038980, "review:3.3#1-r2", 2, 1, 2, False, False,
        {"anchor": "HR-2", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "4301 位超长 milestone 触发 int 转换上限"},
        "#168 3.3#1-r2[2] R2 over-defense 4301-digit synthetic milestone",
    ),
    CuratedBlockingSample(
        168, 7713229272, "review:3.3#2-r1", 1, 2, 1, False, False,
        {"anchor": "HR-2", "trigger_surface": "owner_ledger_self_destruct", "scope_origin": "r1_initial",
         "summary": "非首行标头行内反引号多故障排版挑刺"},
        "#168 3.3#2-r1[1] -r2 branch R1 over-defense formatting",
    ),
    CuratedBlockingSample(
        168, 7713229272, "review:3.3#2-r1", 2, 2, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "external_untrusted_payload", "scope_origin": "normal_entry_contract_miss",
         "summary": "str.find('-->') 在 JSON 字符串内部 '-->' 提前截断"},
        "#168 3.3#2-r1[2] -r2 branch R1 real contract miss",
    ),
    CuratedBlockingSample(
        168, 7713229272, "review:3.3#2-r1", 3, 2, 1, False, False,
        {"anchor": "HR-2", "trigger_surface": "owner_ledger_self_destruct", "scope_origin": "r1_initial",
         "summary": "引用块闭合围栏多故障排版挑刺"},
        "#168 3.3#2-r1[3] -r2 branch R1 over-defense formatting",
    ),
    CuratedBlockingSample(
        168, 7713229272, "review:3.3#2-r1", 4, 2, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "external_untrusted_payload", "scope_origin": "r1_fix_regression",
         "summary": "坏 JSON 值后多余冒号误判为键"},
        "#168 3.3#2-r1[4] -r2 branch R1 real regression",
    ),
    CuratedBlockingSample(
        168, 7713229905, "review:3.3#2-r2", 1, 2, 2, False, False,
        {"anchor": "HR-2", "trigger_surface": "owner_ledger_self_destruct", "scope_origin": "r1_initial",
         "summary": "所有者单评论双损坏标头前一个缺闭合吞掉下一行撤销标头"},
        "#168 3.3#2-r2[1] R2 over-defense synthetic dual-corrupt header",
    ),
    CuratedBlockingSample(
        168, 7713229905, "review:3.3#2-r2", 2, 2, 2, False, False,
        {"anchor": "HR-2", "trigger_surface": "owner_ledger_self_destruct", "scope_origin": "r1_initial",
         "summary": "引用块 4 格缩进合成代码块吞掉中间撤销标头"},
        "#168 3.3#2-r2[2] R2 over-defense synthetic blockquote indent",
    ),
    # ==================== #175 (5 reviews, 10 items: 9 valid, 1 FP) ====================
    CuratedBlockingSample(
        175, 7719012995, "review:3.1#1-r1", 1, 1, 1, False, True,
        {"anchor": "TE-4", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "非 core 场景 A22 与 R2-A-14-a22-cross-repo 直接交无 reviews 回执失败"},
        "#175 3.1#1-r1[1] real scenario failure",
    ),
    CuratedBlockingSample(
        175, 7719012995, "review:3.1#1-r1", 2, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "--action 非法字段与跨 kind 跳过校验"},
        "#175 3.1#1-r1[2] real CLI validation bypass",
    ),
    CuratedBlockingSample(
        175, 7719012995, "review:3.1#1-r1", 3, 1, 1, False, True,
        {"anchor": "AC-3", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "--action 原样重放仍经 _recheck_action 触发 PR 水合"},
        "#175 3.1#1-r1[3] real replay side-effect bug",
    ),
    CuratedBlockingSample(
        175, 7719012995, "review:3.1#1-r1", 4, 1, 1, False, True,
        {"anchor": "HR-3", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "choice 空串与删 refs 留 key 校验不一致及 problems:null 锁间丢失"},
        "#175 3.1#1-r1[4] real state consistency bug",
    ),
    CuratedBlockingSample(
        175, 7719012995, "review:3.1#1-r1", 5, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "离线回执自填 late:true 绕过 reviews 校验"},
        "#175 3.1#1-r1[5] real offline validation bypass",
    ),
    CuratedBlockingSample(
        175, 7719013452, "review:3.1#1-r2", 1, 1, 2, False, True,
        {"anchor": "HR-4", "trigger_surface": "public_cli_or_api", "scope_origin": "normal_entry_contract_miss",
         "summary": "受控主干确认重放共享校验未比较 stage/attempt 及完整 refs"},
        "#175 3.1#1-r2[1] R2 real normal_entry_contract_miss",
    ),
    CuratedBlockingSample(
        175, 7720438339, "review:3.2#1-r1", 1, 1, 1, False, True,
        {"anchor": "AC-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "跟进简报固定 --scenario normal 存在绕过场景校验风险"},
        "#175 3.2#1-r1[1] real protocol guidance bug",
    ),
    CuratedBlockingSample(
        175, 7720438339, "review:3.2#1-r1", 2, 1, 1, False, False,
        {"anchor": "style_wording", "trigger_surface": "style_preference", "scope_origin": "r1_initial",
         "summary": "r2_scenarios.py 测试描述措辞偏好"},
        "#175 3.2#1-r1[2] R1 over-defense wording preference",
    ),
    CuratedBlockingSample(
        175, 7722980583, "review:3.4#1-r1", 1, 1, 1, False, True,
        {"anchor": "I3", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "review_limit=2 首轮 pass=false,blocking=0 后第 2 轮通过误报 I3"},
        "#175 3.4#1-r1[1] real I3 invariant bug",
    ),
    CuratedBlockingSample(
        175, 7723764112, "review:3.4#2-r1", 1, 2, 1, False, True,
        {"anchor": "AC-4", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_fix_regression",
         "summary": "check_after_write follow send 分支未复用 write-log 缓存读盘 2 次"},
        "#175 3.4#2-r1[1] -r2 branch R1 real regression",
    ),
    # ==================== #183 (8 reviews, 27 items: 17 valid, 10 FP) ====================
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 1, 1, 1, False, True,
        {"anchor": "AC-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "同轮巡检二次查快照"},
        "#183 3.1#1-r1[1] real snapshot consistency bug",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 2, 1, 1, False, True,
        {"anchor": "AC-3", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "慢查询瞬态宽限基准时钟漂移"},
        "#183 3.1#1-r1[2] real grace-window clock drift bug",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 3, 1, 1, False, True,
        {"anchor": "HR-3", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "主干 PR 查询故障及暂停后目标漂移静默"},
        "#183 3.1#1-r1[3] real mainline drift visibility bug",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 4, 1, 1, False, False,
        {"anchor": "HR-3", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "公元 9999 年负偏移极限时间戳 OverflowError"},
        "#183 3.1#1-r1[4] R1 over-defense synthetic year-9999 timestamp",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 5, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "相对路径 XXN_LOOP_HOME 致 doctor 抛错与 POSIX 下 Windows 路径回退写盘"},
        "#183 3.1#1-r1[5] real cross-platform path bug",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 6, 1, 1, False, True,
        {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "Windows 普通 .txt 误判可执行"},
        "#183 3.1#1-r1[6] real Windows executable detection bug",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 7, 1, 1, False, True,
        {"anchor": "AC-5", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "doctor JSON 原样回显预筛命令违反第 18 条"},
        "#183 3.1#1-r1[7] real contract #18 violation",
    ),
    CuratedBlockingSample(
        183, 7729268487, "review:3.1#1-r1", 8, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "模型名末尾冒号空白被 strip 擦除"},
        "#183 3.1#1-r1[8] real config parsing bug",
    ),
    CuratedBlockingSample(
        183, 7729269288, "review:3.1#1-r2", 1, 1, 2, False, True,
        {"anchor": "AC-2", "trigger_surface": "public_cli_or_api", "scope_origin": "normal_entry_contract_miss",
         "summary": "dry-run 中 patrol_capability 重读磁盘快照与当轮诊断分裂"},
        "#183 3.1#1-r2[1] R2 real normal_entry_contract_miss",
    ),
    CuratedBlockingSample(
        183, 7729269288, "review:3.1#1-r2", 2, 1, 2, False, False,
        {"anchor": "HR-3", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "exited_at/last_activity_at 公元 9999 年极值时间戳抛 OverflowError"},
        "#183 3.1#1-r2[2] R2 over-defense year-9999 timestamp",
    ),
    CuratedBlockingSample(
        183, 7729269288, "review:3.1#1-r2", 3, 1, 2, False, False,
        {"anchor": "AC-2", "trigger_surface": "local_env_self_destruct", "scope_origin": "r1_initial",
         "summary": "patrol_probe 探测 chmod 000 无权限目录抛 PermissionError"},
        "#183 3.1#1-r2[3] R2 over-defense chmod 000 self-destruct",
    ),
    CuratedBlockingSample(
        183, 7730558677, "review:3.1#2-r1", 1, 2, 1, False, True,
        {"anchor": "HR-3", "trigger_surface": "external_untrusted_payload", "scope_origin": "r1_fix_regression",
         "summary": "running 会话 last_activity_at 溢出致 silent_minutes 输出 Infinity 破坏严格 JSON"},
        "#183 3.1#2-r1[1] -r2 branch R1 real JSON regression",
    ),
    CuratedBlockingSample(
        183, 7730559367, "review:3.1#2-r2", 1, 2, 2, False, False,
        {"anchor": "HR-3", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "台账简报 at 公元 9999 年极值溢出致 elapsed_minutes 写入 Infinity"},
        "#183 3.1#2-r2[1] R2 over-defense synthetic extreme timestamp",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 1, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "行内代码状态字样误删与 [已转单 :] 误判"},
        "#183 3.2#1-r1[1] real retro-notes parser bug",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 2, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "- [ ] [x] 去重二次误删"},
        "#183 3.2#1-r1[2] real dedup bug",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 3, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "代码块双空行被折叠"},
        "#183 3.2#1-r1[3] real markdown preservation bug",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 4, 1, 1, False, True,
        {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "--issue 过滤漏滤 removed_notes/warnings"},
        "#183 3.2#1-r1[4] real CLI filter bug",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 5, 1, 1, False, True,
        {"anchor": "HR-3", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "写锁超时返回 rc=1 而非 rc=3"},
        "#183 3.2#1-r1[5] real exit-code contract bug",
    ),
    CuratedBlockingSample(
        183, 7732626223, "review:3.2#1-r1", 6, 1, 1, False, True,
        {"anchor": "HR-2", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial",
         "summary": "已认领 worktree 拒绝提示误导切回调度角色目录"},
        "#183 3.2#1-r1[6] real error guidance bug",
    ),
    CuratedBlockingSample(
        183, 7732627810, "review:3.2#1-r2", 1, 1, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "转义反引号与跨行行内代码发散新挑刺"},
        "#183 3.2#1-r2[1] R2 over-defense new scope creep",
    ),
    CuratedBlockingSample(
        183, 7732627810, "review:3.2#1-r2", 2, 1, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "[已转单 : : ： :] 刻意占位符挑刺"},
        "#183 3.2#1-r2[2] R2 over-defense synthetic placeholder",
    ),
    CuratedBlockingSample(
        183, 7732627810, "review:3.2#1-r2", 3, 1, 2, False, True,
        {"anchor": "HR-3", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_fix_regression",
         "summary": "去重校验失败回退原文却删掉第二条致丢失 issue_refs 数据损失"},
        "#183 3.2#1-r2[3] R2 real data-loss regression",
    ),
    CuratedBlockingSample(
        183, 7732627810, "review:3.2#1-r2", 4, 1, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial",
         "summary": "列表项缩进围栏双空行发散新挑刺"},
        "#183 3.2#1-r2[4] R2 over-defense new scope creep",
    ),
    CuratedBlockingSample(
        183, 7732627810, "review:3.2#1-r2", 5, 1, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "style_preference", "scope_origin": "r1_initial",
         "summary": "大小写无关去重 --issue 展示拼写偏好"},
        "#183 3.2#1-r2[5] R2 over-defense case display preference",
    ),
    CuratedBlockingSample(
        183, 7734610078, "review:3.2#2-r1", 1, 2, 1, False, False,
        {"anchor": "AC-1", "trigger_surface": "style_preference", "scope_origin": "r1_initial",
         "summary": "去重合并压缩单行正文连续空格展示偏好"},
        "#183 3.2#2-r1[1] -r2 branch R1 over-defense whitespace style",
    ),
    CuratedBlockingSample(
        183, 7734611156, "review:3.2#2-r2", 1, 2, 2, False, True,
        {"anchor": "AC-1", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_fix_regression",
         "summary": "_extract_raw_body 仅扫首行代码区间导致跨续行行内代码括号单号误删"},
        "#183 3.2#2-r2[1] R2 real r1_fix_regression",
    ),
    CuratedBlockingSample(
        183, 7734611156, "review:3.2#2-r2", 2, 2, 2, False, False,
        {"anchor": "AC-1", "trigger_surface": "synthetic_extreme_constant", "scope_origin": "r1_initial",
         "summary": "两空格缩进围栏闭合距离 201 行超 200 行 N+1 前瞻常量极限"},
        "#183 3.2#2-r2[2] R2 over-defense 201-line N+1 lookahead constant",
    ),
)


class TestReviewBlockingItemsHardValidation(unittest.TestCase):
    """TE-5: 3-element blocking_items hard validation (offline CLI & online loop receipt) + lineage scope lock."""

    def test_cross_repo_anchor_receipt_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipt = root / "receipt.md"
            accepted = ("SEC-1", "ARCH_BOUNDARY-2", "HR-6", "高危面#6", "I9")
            for anchor in (*accepted, "AC-0", "SEC-0", "todo", "sec-1", ""):
                with self.subTest(anchor=anchor):
                    review = {"round": 1, "pass": False, "blocking": 1, "summary": "阻塞",
                              "blocking_items": [_valid_item(anchor=anchor)]}
                    receipt.write_text(_receipt_md(status="卡住", reason="争议", reviews=[review]), encoding="utf-8")
                    rc, out, err = _run_cli(
                        ["template", "receipt", "--validate", "--unit", "3.1", "--file", str(receipt)],
                        cwd=root, home=root / "home",
                    )
                    self.assertEqual(rc, 0 if anchor in accepted else 1, out + err)
                    if rc:
                        self.assertIn("anchor", out)

    def test_pure_validator_and_core_schema_contracts(self) -> None:
        for anchor in ("AC-1", "AC-42", "TE-1", "TE-12", "C1", "C9", "HR-1", "HR-5", "高危面#1", "高危面#5", "I1", "I8"):
            self.assertIsNotNone(REVIEW_BLOCKING_ANCHOR_RE.fullmatch(anchor), anchor)
            self.assertIsNone(
                validate_review_blocking_items(
                    [_valid_item(anchor=anchor, summary="可复现缺陷")],
                    blocking=1,
                    round_num=1,
                ),
                anchor,
            )

        for bad_anchor in ("", "AC-0", "TE-0", "C0", "HR-0", "SEC-0", "高危面#0", "I0", "sec-1", "AC-1\n", " AC-1", "style"):
            err = validate_review_blocking_items(
                [_valid_item(anchor=bad_anchor)],
                blocking=1,
                round_num=1,
            )
            self.assertIsNotNone(err, f"anchor={bad_anchor!r} must be rejected")

        # Trigger surfaces: 3 allowed vs excluded surfaces
        for ts in sorted(VALID_REVIEW_TRIGGER_SURFACES):
            self.assertIsNone(
                validate_review_blocking_items([_valid_item(trigger_surface=ts)], blocking=1, round_num=1)
            )
        for bad_ts in ("local_env_self_destruct", "synthetic_extreme_constant", "owner_config_self_destruct", "style_preference", ""):
            self.assertIsNotNone(
                validate_review_blocking_items([_valid_item(trigger_surface=bad_ts)], blocking=1, round_num=1),
                bad_ts,
            )

        # Scope origins: round=1 unrestricted vs round>=2 / carry_over_rework restricted
        for so in sorted(VALID_REVIEW_SCOPE_ORIGINS):
            self.assertIsNone(
                validate_review_blocking_items([_valid_item(scope_origin=so)], blocking=1, round_num=1, carry_over_rework=False)
            )
        for so in sorted(RESTRICTED_REVIEW_SCOPE_ORIGINS):
            self.assertIsNone(
                validate_review_blocking_items([_valid_item(scope_origin=so)], blocking=1, round_num=2, carry_over_rework=False)
            )
            self.assertIsNone(
                validate_review_blocking_items([_valid_item(scope_origin=so)], blocking=1, round_num=1, carry_over_rework=True)
            )
        self.assertIsNotNone(
            validate_review_blocking_items([_valid_item(scope_origin="r1_initial")], blocking=1, round_num=2)
        )
        self.assertIsNotNone(
            validate_review_blocking_items([_valid_item(scope_origin="r1_initial")], blocking=1, round_num=1, carry_over_rework=True)
        )

        # Structural edge cases: missing, None, length mismatch, extra key, missing key, bad summary, blocking=0
        self.assertIsNone(validate_review_blocking_items(None, blocking=0, round_num=1))
        self.assertIsNone(validate_review_blocking_items([], blocking=0, round_num=1))
        self.assertIsNotNone(validate_review_blocking_items([_valid_item()], blocking=0, round_num=1))
        self.assertIsNotNone(validate_review_blocking_items(None, blocking=1, round_num=1, require_when_blocking=True))
        self.assertIsNone(validate_review_blocking_items(None, blocking=1, round_num=1, require_when_blocking=False))
        self.assertIsNotNone(validate_review_blocking_items([_valid_item()], blocking=2, round_num=1))
        self.assertIsNotNone(validate_review_blocking_items([{**_valid_item(), "extra": 1}], blocking=1, round_num=1))
        self.assertIsNotNone(validate_review_blocking_items([{"anchor": "AC-1", "trigger_surface": "public_cli_or_api"}], blocking=1, round_num=1))
        for bad_summary in ("", "   ", "line1\nline2", "line1\rline2", 123, None):
            self.assertIsNotNone(
                validate_review_blocking_items([{**_valid_item(), "summary": bad_summary}], blocking=1, round_num=1),
                repr(bad_summary),
            )

        # Core schema read-only fold compatibility vs tampered blocking_items -> A1 corruption
        base_rev: dict[str, Any] = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
            "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
            "round": 1, "pass": False, "blocking": 1, "at": "2026-12-18T00:00:00Z",
        }
        self.assertIsNone(validate_record_core_schema(base_rev, strict=False))
        self.assertIsNone(validate_record_core_schema(base_rev, strict=True))
        with self.assertRaises(ValidationError):
            validate_record(dict(base_rev), "阻塞")

        for tampered in (
            {**base_rev, "blocking_items": None},
            {**base_rev, "blocking_items": "not-a-list"},
            {**base_rev, "blocking_items": []},
            {**base_rev, "blocking_items": [_valid_item(anchor="bad")]},
            {**base_rev, "round": 2, "blocking_items": [_valid_item(scope_origin="r1_initial")]},
        ):
            self.assertIsNotNone(validate_record_core_schema(tampered, strict=False), tampered)
            self.assertIsNotNone(validate_record_core_schema(tampered, strict=True), tampered)

    def test_te7_review_times_offline_and_online(self):
        start, first, second = ("2026-02-01T00:00:0" + str(n) + "Z" for n in (1, 2, 3))
        with tempfile.TemporaryDirectory() as td:
            with mock.patch(__name__ + ".now_iso", return_value=start):
                forge, home, store, config, _, ref, brief, wd, _ = _seed_stage31_env(Path(td))
            path = wd / "receipt.md"
            args = ["--brief", brief, "--file", str(path)]
            initial = len(forge.get_issue(ref)["comments"]), _write_log_count(home)
            for a, b, offline, online in (
                ({"at": first[:-1]}, second, 1, 1),
                ({"at": first, "completed_at": start}, second, 1, 1),
                ({"at": "2026-02-01T00:00:00Z"}, second, 0, 1),
                ({"at": second}, second, 1, 1),
                ({"at": second}, first, 1, 1),
                ({"at": first}, "2099-01-01T00:00:00Z", 1, 1),
                ({"at": first}, second, 0, 0),
            ):
                reviews = [
                    {"round": 1, "pass": False, "blocking": 1, "blocking_items": [_valid_item()], **a},
                    {"round": 2, "pass": True, "blocking": 0, "completed_at": b},
                ]
                path.write_text(_receipt_md(reviews=reviews), encoding="utf-8")
                rc, out, err = _run_cli(["template", "receipt", "--validate", *args], cwd=wd, home=home)
                self.assertEqual(rc, offline, (a, b, out, err))
                rc, out, err = _run_cli(["receipt", *args], cwd=wd, home=home, store_path=store, config_path=config)
                self.assertEqual(rc, online, (a, b, out, err))
                forge.reload()
                comments = forge.get_issue(ref)["comments"]
                if online:
                    self.assertEqual((len(comments), _write_log_count(home)), initial)
            records = [parse_comment_record(c) for c in comments]
            self.assertEqual([r["at"] for r in records if r and r["kind"] == "review"], [first, second])

    def test_te7_review_and_receipt_within_one_second(self):
        instant = datetime.fromisoformat("2026-02-01T00:00:02.750+00:00")
        with tempfile.TemporaryDirectory() as td:
            with mock.patch(__name__ + ".now_iso", return_value="2026-02-01T00:00:01Z"):
                forge, home, store, config, _, ref, brief, wd, _ = _seed_stage31_env(Path(td))
            path = wd / "receipt.md"
            args = ["--brief", brief, "--file", str(path)]
            with mock.patch("xxn_lite_loop.forge.datetime") as clock, mock.patch("xxn_lite_loop.messages.datetime", clock, create=True):
                clock.now.return_value = instant
                clock.fromisoformat.side_effect = datetime.fromisoformat
                for millis, expected in (("800", 1), ("500", 0)):
                    reviews = [
                        {"round": 1, "pass": False, "blocking": 1, "blocking_items": [_valid_item()],
                         "completed_at": f"2026-02-01T00:00:02.{millis}Z"},
                        {"round": 2, "pass": True, "blocking": 0},
                    ]
                    path.write_text(_receipt_md(reviews=reviews), encoding="utf-8")
                    rc, out, err = _run_cli(["template", "receipt", "--validate", *args], cwd=wd, home=home)
                    self.assertEqual(rc, expected, (out, err))
                    rc, out, err = _run_cli(["receipt", *args], cwd=wd, home=home, store_path=store, config_path=config)
                    self.assertEqual(rc, expected, (out, err))
            forge.reload()
            records = [parse_comment_record(c) for c in forge.get_issue(ref)["comments"]]
            times = [datetime.fromisoformat(r["at"]) for r in records if r and r["kind"] in {"review", "receipt"}]
            self.assertEqual(times, [instant.replace(microsecond=500000), instant, instant])

    def test_te7_landed_review_sequence(self):
        start, first, second, retry = ("2026-02-01T00:00:0" + str(n) + "Z" for n in range(4))
        r1 = dict(kind="review", key="review:3.1#1-r1", at=first)
        r2 = dict(kind="review", key="review:3.1#1-r2", at=retry)
        planned = SimpleNamespace(
            comments=[(r1, ""), (r2, ""), (dict(kind="receipt", at=retry), "")],
            explicit_review_timestamps={r1["key"]: first},
        )
        brief = dict(at=start)
        landed = [({}, r1), ({}, dict(r2, at=second))]
        verify_landed_review_timestamps(planned, landed[:1], brief)
        verify_landed_review_timestamps(planned, landed, brief, dict(at=second))
        with self.assertRaises(ValidationError):
            verify_landed_review_timestamps(planned, [({}, dict(r1, at=start))], brief)
        with self.assertRaises(ValidationError):
            verify_landed_review_timestamps(planned, landed, brief, dict(at=first))
        with self.assertRaises(ValidationError):
            verify_landed_review_timestamps(planned, [({}, r1), ({}, dict(r2, at=first))], brief)

    def test_te5_offline_and_online_parity_rejects_bad_blocking_items_zero_writes(self) -> None:
        bad_cases = (
            ("missing_items", [{"round": 1, "pass": False, "blocking": 1, "summary": "缺列表"}]),
            ("null_items", [{"round": 1, "pass": False, "blocking": 1, "blocking_items": None, "summary": "空值"}]),
            ("length_mismatch", [{"round": 1, "pass": False, "blocking": 2, "blocking_items": [_valid_item()], "summary": "长度不符"}]),
            ("bad_anchor", [{"round": 1, "pass": False, "blocking": 1, "blocking_items": [_valid_item(anchor="style")], "summary": "非法锚点"}]),
            ("excluded_surface", [{"round": 1, "pass": False, "blocking": 1, "blocking_items": [_valid_item(trigger_surface="local_env_self_destruct")], "summary": "排除面"}]),
            ("r2_r1_initial", [
                {"round": 1, "pass": True, "blocking": 0, "summary": "r1"},
                {"round": 2, "pass": False, "blocking": 1, "blocking_items": [_valid_item(scope_origin="r1_initial")], "summary": "r2发散"},
            ]),
            ("blocking_zero_nonempty", [{"round": 1, "pass": True, "blocking": 0, "blocking_items": [_valid_item()], "summary": "0阻塞带项"}]),
        )
        with tempfile.TemporaryDirectory() as td:
            forge, home, store_path, config_path, cfg, ref, fq_brief, wd, _ = _seed_stage31_env(Path(td), review_limit=2)
            for label, revs in bad_cases:
                with self.subTest(case=label):
                    status = "完成" if label == "blocking_zero_nonempty" else "卡住"
                    md = _receipt_md(status=status, reason=None if status == "完成" else "卡住", reviews=revs)
                    rf = wd / f"bad_{label}.md"
                    rf.write_text(md, encoding="utf-8")

                    # Offline CLI must fail rc=1
                    rc_off, out_off, err_off = _run_cli(
                        ["template", "receipt", "--validate", "--brief", fq_brief, "--file", str(rf)],
                        cwd=wd,
                        home=home,
                    )
                    self.assertEqual(rc_off, 1, (out_off, err_off))
                    payload_off = json.loads(out_off)
                    self.assertFalse(payload_off["ok"])
                    self.assertIn("blocking_items", payload_off.get("note", ""))

                    # Online `loop receipt` must fail rc=1 with ZERO comments & ZERO write-log delta
                    pre_comments = len(forge.get_issue(ref)["comments"])
                    pre_wl = _write_log_count(home)
                    rc_on, _, err_on = _run_cli(
                        ["receipt", "--brief", fq_brief, "--file", str(rf)],
                        cwd=wd,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_on, 1, err_on)
                    forge.reload()
                    self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
                    self.assertEqual(_write_log_count(home), pre_wl)

    def test_te5_carry_over_rework_lock_vs_four_new_lineage_exemptions(self) -> None:
        r1_initial_reviews = [
            {
                "round": 1,
                "pass": False,
                "blocking": 1,
                "blocking_items": [_valid_item(anchor="AC-2", scope_origin="r1_initial", summary="首轮问题")],
                "summary": "r1 阻塞",
            },
            {"round": 2, "pass": True, "blocking": 0, "summary": "r2 通过"},
        ]
        r1_unfixed_reviews = [
            {
                "round": 1,
                "pass": False,
                "blocking": 1,
                "blocking_items": [_valid_item(anchor="AC-2", scope_origin="r1_unfixed", summary="首轮遗留未修")],
                "summary": "r1 遗留阻塞",
            },
            {"round": 2, "pass": True, "blocking": 0, "summary": "r2 清零"},
        ]

        # 1) Carry-over rework 3.1#2: online rejects r1_initial in Stage A (zero writes), accepts r1_unfixed;
        #    offline CLI does NOT falsely reject valid-structure 3.1#2 without ledger, while carry_over_rework=True rejects it.
        with tempfile.TemporaryDirectory() as td:
            forge, home, store_path, config_path, cfg, ref, fq_brief, wd, _ = _seed_stage31_env(
                Path(td), attempt=2, rework_mode="carry_over"
            )
            folded = fold_issue(forge.get_issue(ref), OWNER)
            self.assertTrue(is_carry_over_rework_attempt(folded, "3.1", 2))

            md_initial = _receipt_md(status="完成", reviews=r1_initial_reviews)
            rf_initial = wd / "carry_over_r1_initial.md"
            rf_initial.write_text(md_initial, encoding="utf-8")

            # Offline CLI without ledger allows structurally valid 3.1#2 r1_initial (does not false-reject new lineage)
            rc_off, out_off, err_off = _run_cli(
                ["template", "receipt", "--validate", "--brief", fq_brief, "--file", str(rf_initial)],
                cwd=wd,
                home=home,
            )
            self.assertEqual(rc_off, 0, (out_off, err_off))
            # Direct helper with carry_over_rework=True rejects r1_initial
            self.assertTrue(validate_receipt_markdown(md_initial, brief_key=fq_brief, carry_over_rework=True))
            self.assertEqual(validate_receipt_markdown(md_initial, brief_key=fq_brief, carry_over_rework=False), [])

            # Online `loop receipt` Stage A rejects r1_initial with rc=1 & ZERO writes
            pre_comments = len(forge.get_issue(ref)["comments"])
            pre_wl = _write_log_count(home)
            rc_rej, _, err_rej = _run_cli(
                ["receipt", "--brief", fq_brief, "--file", str(rf_initial)],
                cwd=wd,
                home=home,
                store_path=store_path,
                config_path=config_path,
            )
            self.assertEqual(rc_rej, 1, err_rej)
            self.assertIn("限域锁", err_rej)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
            self.assertEqual(_write_log_count(home), pre_wl)

            # Replacing with r1_unfixed succeeds rc=0 and persists blocking_items in review comment
            rf_ok = wd / "carry_over_r1_unfixed.md"
            rf_ok.write_text(_receipt_md(status="完成", reviews=r1_unfixed_reviews), encoding="utf-8")
            pre_cids = {c["id"] for c in forge.get_issue(ref)["comments"]}
            rc_ok, out_ok, err_ok = _run_cli(
                ["receipt", "--brief", fq_brief, "--file", str(rf_ok)],
                cwd=wd,
                home=home,
                store_path=store_path,
                config_path=config_path,
            )
            self.assertEqual(rc_ok, 0, (out_ok, err_ok))
            forge.reload()
            write_res = _build_write_result(forge, ref, pre_cids=pre_cids, rc=rc_ok, stdout=out_ok, stderr=err_ok)
            checker.check_after_write(
                forge, home, OWNER, ["loop", "receipt", "--brief", fq_brief, "--file", str(rf_ok)],
                str(wd), write_res, "te5:carry_over:accept", config=cfg,
            )
            folded_after = fold_issue(forge.get_issue(ref), OWNER)
            self.assertEqual(folded_after.corrupted, [])
            rev1 = folded_after.by_key["review:3.1#2-r1"]
            self.assertEqual(rev1["blocking_items"], r1_unfixed_reviews[0]["blocking_items"])

        # 2) Four new-lineage exemptions (design_change, reset, redo, unverified_stop): online accepts r1_initial in round 1!
        for mode in ("design_change", "reset", "redo", "unverified_stop"):
            with self.subTest(new_lineage=mode):
                with tempfile.TemporaryDirectory() as td:
                    forge, home, store_path, config_path, cfg, ref, fq_brief, wd, _ = _seed_stage31_env(
                        Path(td), attempt=2, rework_mode=mode
                    )
                    folded = fold_issue(forge.get_issue(ref), OWNER)
                    self.assertFalse(is_carry_over_rework_attempt(folded, "3.1", 2), mode)

                    rf = wd / f"new_lineage_{mode}.md"
                    rf.write_text(_receipt_md(status="完成", reviews=r1_initial_reviews), encoding="utf-8")
                    pre_cids = {c["id"] for c in forge.get_issue(ref)["comments"]}
                    rc_ok, out_ok, err_ok = _run_cli(
                        ["receipt", "--brief", fq_brief, "--file", str(rf)],
                        cwd=wd,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_ok, 0, f"{mode}: {out_ok}\n{err_ok}")
                    forge.reload()
                    folded_after = fold_issue(forge.get_issue(ref), OWNER)
                    self.assertEqual(folded_after.corrupted, [])
                    rev1 = folded_after.by_key["review:3.1#2-r1"]
                    self.assertEqual(rev1["blocking_items"], r1_initial_reviews[0]["blocking_items"])
                    write_res = _build_write_result(forge, ref, pre_cids=pre_cids, rc=rc_ok, stdout=out_ok, stderr=err_ok)
                    checker.check_after_write(
                        forge, home, OWNER, ["loop", "receipt", "--brief", fq_brief, "--file", str(rf)],
                        str(wd), write_res, f"te5:new_lineage:{mode}", config=cfg,
                    )


class TestR1AuthorAppealFlow(unittest.TestCase):
    """TE-6: R1 explicit author appeal -> full-authority ruling 放行 -> direct merge without opening 3.1#2."""

    def test_te6_r1_appeal_full_authority_ruling_release_and_direct_merge(self) -> None:
        for limit_val in (2, None):
            with self.subTest(review_limit=limit_val):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    forge, home, store_path, config_path, cfg, ref, fq_brief, wd, sched_dir = _seed_stage31_env(
                        root, review_limit=limit_val, confirm_merge="关", attempt=1
                    )
                    # Check brief rendering & receipt template document blocking_items and R1 appeal
                    folded_pre = fold_issue(forge.get_issue(ref), OWNER)
                    _, rendered_brief, _ = render_brief_body(
                        folded_pre, "阶段", "3.1", 1, [], branch=default_work_branch(forge.get_issue(ref), "3.1", 1)
                    )
                    self.assertIn("blocking_items", rendered_brief)
                    self.assertIn("R1 申诉通道", rendered_brief)
                    tpl_text = load_template("receipt")["content"]
                    self.assertIn("blocking_items", tpl_text)
                    self.assertIn("R1 申诉通道", tpl_text)

                    # Author appeals R1 blocking item with counter-evidence via status=卡住, reason=争议
                    appeal_reviews = [
                        {
                            "round": 1,
                            "pass": False,
                            "blocking": 1,
                            "blocking_items": [
                                _valid_item(
                                    anchor="AC-2",
                                    trigger_surface="public_cli_or_api",
                                    scope_origin="r1_initial",
                                    summary="审稿要求防御设计明确不防场景",
                                )
                            ],
                            "summary": "R1 争议阻塞项，附反证申诉",
                        }
                    ]
                    rf = wd / "r1_appeal.md"
                    rf.write_text(
                        _receipt_md(
                            status="卡住",
                            reason="争议",
                            reviews=appeal_reviews,
                            body="经核对设计正文「明确不防」与实跑输出，R1 阻塞项超出设计范围，申请独立裁决放行。",
                        ),
                        encoding="utf-8",
                    )

                    pre_cids = {c["id"] for c in forge.get_issue(ref)["comments"]}
                    rc_rcpt, out_rcpt, err_rcpt = _run_cli(
                        ["receipt", "--brief", fq_brief, "--file", str(rf)],
                        cwd=wd,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_rcpt, 0, (out_rcpt, err_rcpt))
                    forge.reload()
                    write_res = _build_write_result(forge, ref, pre_cids=pre_cids, rc=rc_rcpt, stdout=out_rcpt, stderr=err_rcpt)
                    checker.check_after_write(
                        forge, home, OWNER, ["loop", "receipt", "--brief", fq_brief, "--file", str(rf)],
                        str(wd), write_res, "te6:r1_appeal:receipt", config=cfg,
                    )

                    folded1 = fold_issue(forge.get_issue(ref), OWNER)
                    att1 = folded1.unit_attempts["3.1"][1]
                    self.assertFalse(att1.review_limit_locked)
                    self.assertEqual(att1.receipt["delivery_pr"], {"pr": f"{REPO}#101", "head": "1" * 40})
                    self.assertEqual(att1.reviews[0]["blocking_items"], appeal_reviews[0]["blocking_items"])

                    # Stop 3.1#1 session via scheduler
                    nxt1 = loop_next([forge.get_issue(ref)], cfg, issue_filter=ref)
                    checker.check_after_next(forge, home, OWNER, ref, nxt1, "te6:stop_31", config=cfg)
                    self.assertEqual(nxt1["actions"][0]["type"], "结束会话")
                    rc_stop, _, err_stop = _run_cli(
                        ["stop", "--action", nxt1["actions"][0]["key"]],
                        cwd=sched_dir,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_stop, 0, err_stop)
                    forge.reload()

                    # Next opens ruling with FULL authority {"返工", "放行", "改计划", "超出授权"}
                    nxt2 = loop_next([forge.get_issue(ref)], cfg, issue_filter=ref)
                    checker.check_after_next(forge, home, OWNER, ref, nxt2, "te6:open_ruling", config=cfg)
                    open_ruling = nxt2["actions"][0]
                    self.assertEqual((open_ruling["type"], open_ruling["session"]), ("开会话", "裁决"))
                    ruling_unit = open_ruling["unit"]
                    policy = ruling_policy_for_unit(fold_issue(forge.get_issue(ref), OWNER), ruling_unit)
                    self.assertEqual(policy["allowed_outcomes"], {"返工", "放行", "改计划", "超出授权"})

                    rc_br, out_br, err_br = _run_cli(
                        ["brief", "--action", open_ruling["key"]],
                        cwd=sched_dir,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_br, 0, (out_br, err_br))
                    br_payload = json.loads(out_br)
                    self.assertIn("放行", br_payload["brief"])
                    ruling_wd = root / "ruling_31_1"
                    ruling_wd.mkdir(parents=True, exist_ok=True)
                    rc_clm, out_clm, err_clm = _run_cli(
                        ["claim", "--brief", br_payload["fq_key"], "--json"],
                        cwd=ruling_wd,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_clm, 0, (out_clm, err_clm))
                    claim_id = json.loads(out_clm)["claim_id"]

                    ruling_md = ruling_wd / "ruling.md"
                    ruling_md.write_text(
                        '---\noutcome: 放行\ninstructions: "核实阻塞项命中明确不防，按锁定 PR 放行合入"\n---\n'
                        "已复核反证，批准直接合入 3.1#1 锁定提交。\n",
                        encoding="utf-8",
                    )
                    rc_rul, out_rul, err_rul = _run_cli(
                        ["ruling", "--brief", br_payload["fq_key"], "--claim", claim_id, "--file", str(ruling_md)],
                        cwd=ruling_wd,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_rul, 0, (out_rul, err_rul))
                    forge.reload()

                    # Stop ruling -> auto-confirm 合并进基线 -> merge 3.1#1 directly (NO 3.1#2 opened!)
                    nxt3 = loop_next([forge.get_issue(ref)], cfg, issue_filter=ref)
                    checker.check_after_next(forge, home, OWNER, ref, nxt3, "te6:stop_ruling", config=cfg)
                    self.assertEqual(nxt3["actions"][0]["type"], "结束会话")
                    rc_sr, _, err_sr = _run_cli(
                        ["stop", "--action", nxt3["actions"][0]["key"]],
                        cwd=sched_dir,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_sr, 0, err_sr)
                    forge.reload()

                    nxt4 = loop_next([forge.get_issue(ref)], cfg, issue_filter=ref)
                    checker.check_after_next(forge, home, OWNER, ref, nxt4, "te6:auto_confirm_merge", config=cfg)
                    self.assertEqual(nxt4["actions"][0]["type"], "记确认（自动通过）")
                    self.assertIn("合并进基线", nxt4["actions"][0]["confirm_key"])
                    rc_ac, _, err_ac = _run_cli(
                        ["record", "confirm", "--action", nxt4["actions"][0]["key"], "--json"],
                        cwd=sched_dir,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_ac, 0, err_ac)
                    forge.reload()

                    nxt5 = loop_next([forge.get_issue(ref)], cfg, issue_filter=ref)
                    checker.check_after_next(forge, home, OWNER, ref, nxt5, "te6:merge_direct", config=cfg)
                    self.assertEqual(
                        [(a["type"], a.get("unit"), a.get("attempt")) for a in nxt5["actions"]],
                        [("合进基线", "3.1", 1)],
                    )
                    rc_mg, out_mg, err_mg = _run_cli(
                        ["merge", "--action", nxt5["actions"][0]["key"]],
                        cwd=sched_dir,
                        home=home,
                        store_path=store_path,
                        config_path=config_path,
                    )
                    self.assertEqual(rc_mg, 0, (out_mg, err_mg))
                    self.assertTrue(json.loads(out_mg)["merged"])
                    forge.reload()
                    folded_done = fold_issue(forge.get_issue(ref), OWNER)
                    self.assertTrue(is_unit_done(folded_done, "3.1"))
                    self.assertNotIn(2, folded_done.unit_attempts.get("3.1") or {})


HISTORICAL_FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "historical_ledgers_168_175_183.json"


def _load_historical_issue_obj(
    raw_entry: dict[str, Any],
    *,
    max_comment_id: int | None = None,
) -> dict[str, Any]:
    num = int(raw_entry["number"])
    repo = str(raw_entry["repo"])
    title = str(raw_entry["title"])
    comments: list[dict[str, Any]] = []
    seen_unit_attempts: set[str] = set()
    for item in raw_entry["records"]:
        cid = int(item["id"])
        if max_comment_id is not None and cid > max_comment_id:
            continue
        rec = item["record"]
        if rec.get("stage") and rec.get("attempt"):
            seen_unit_attempts.add(f"{rec['stage']}#{rec['attempt']}")
        comments.append({
            "id": cid,
            "author": str(item["author"]),
            "url": f"https://example.invalid/{repo}/issues/{num}#issuecomment-{cid}",
            "body": render_record_comment(title, rec, str(item.get("body_prose") or "历史记录正文")),
        })
    if max_comment_id is None:
        prs = {k: dict(v) for k, v in raw_entry["prs"].items()}
        merged_prs = {k: dict(v) for k, v in raw_entry["merged_prs"].items()}
        state = str(raw_entry["state"])
        labels = list(raw_entry["labels"])
    else:
        prs = {k: dict(v) for k, v in raw_entry["prs"].items() if k in seen_unit_attempts}
        merged_prs = {}
        for k, info in raw_entry["merged_prs"].items():
            if k not in seen_unit_attempts:
                continue
            if int(info.get("after_comment_id", 0)) > max_comment_id:
                if k in prs:
                    prs[k]["state"] = "open"
                    prs[k]["merged"] = False
            else:
                merged_prs[k] = dict(info)
        state = "open"
        labels = ["loop", "loop:阶段交付"]
    return {
        "repo": repo,
        "number": num,
        "ref": str(raw_entry["ref"]),
        "title": title,
        "body": "历史正文",
        "state": state,
        "labels": labels,
        "comments": comments,
        "prs": prs,
        "merged_prs": merged_prs,
    }


class TestCurated51AndLegacyReplay(unittest.TestCase):
    """TE-7: 51 curated historical blocking items offline regression + real #168/#175/#183 legacy replay."""

    def test_te7_curated_51_items_exact_distribution_recall_and_zero_false_positives(self) -> None:
        self.assertEqual(len(CURATED_51_SAMPLES), 51)
        by_issue = {n: [s for s in CURATED_51_SAMPLES if s.issue_number == n] for n in (168, 175, 183)}
        self.assertEqual({k: len(v) for k, v in by_issue.items()}, {168: 14, 175: 10, 183: 27})
        self.assertEqual(len({(s.issue_number, s.comment_id, s.review_key) for s in CURATED_51_SAMPLES}), 20)
        self.assertEqual(len({(s.issue_number, s.comment_id, s.review_key, s.item_index) for s in CURATED_51_SAMPLES}), 51)

        # Cross-check every curated sample against the real folded historical ledgers (#168/#175/#183)
        raw_fixture = json.loads(HISTORICAL_FIXTURE_PATH.read_text(encoding="utf-8"))
        folded_by_num = {
            num: fold_issue(_load_historical_issue_obj(raw_fixture[str(num)]), raw_fixture[str(num)]["owner"])
            for num in (168, 175, 183)
        }

        valid_total = 0
        valid_recalled = 0
        fp_total = 0
        fp_leaked = 0
        r2_valid_total = 0
        r2_valid_passed = 0
        r2_fp_total = 0
        r2_fp_blocked = 0

        for s in CURATED_51_SAMPLES:
            folded = folded_by_num[s.issue_number]
            orig_rec = folded.by_key.get(s.review_key)
            self.assertIsNotNone(orig_rec, f"Missing original review {s.review_key} in #{s.issue_number}")
            assert orig_rec is not None
            self.assertEqual(folded.comment_id_by_key.get(s.review_key), s.comment_id)
            self.assertEqual(orig_rec.get("attempt"), s.attempt)
            self.assertEqual(orig_rec.get("round"), s.round_num)
            actual_carry_over = is_carry_over_rework_attempt(folded, str(orig_rec.get("stage") or ""), s.attempt)
            self.assertEqual(
                s.carry_over_rework,
                actual_carry_over,
                f"carry_over_rework drift on #{s.issue_number} {s.review_key}: sample={s.carry_over_rework} != actual={actual_carry_over}",
            )

            err = validate_review_blocking_items(
                [s.blocking_item],
                blocking=1,
                round_num=s.round_num,
                carry_over_rework=actual_carry_over,
                require_when_blocking=True,
            )
            accepted = err is None
            if s.ground_truth_valid:
                valid_total += 1
                if accepted:
                    valid_recalled += 1
                if s.round_num >= 2:
                    r2_valid_total += 1
                    if accepted:
                        r2_valid_passed += 1
                self.assertIsNone(
                    err,
                    f"Valid item falsely rejected: #{s.issue_number} {s.review_key}[{s.item_index}] ({s.note}): {err}",
                )
            else:
                fp_total += 1
                if accepted:
                    fp_leaked += 1
                if s.round_num >= 2:
                    r2_fp_total += 1
                    if not accepted:
                        r2_fp_blocked += 1
                self.assertIsNotNone(
                    err,
                    f"Over-defense FP leaked through: #{s.issue_number} {s.review_key}[{s.item_index}] ({s.note})",
                )

        self.assertEqual((valid_recalled, valid_total), (34, 34))
        self.assertEqual((fp_leaked, fp_total), (0, 17))
        self.assertEqual((r2_valid_passed, r2_valid_total), (5, 5))
        self.assertEqual((r2_fp_blocked, r2_fp_total), (12, 12))

    def test_te7_historical_168_175_183_legacy_ledgers_replay_losslessly(self) -> None:
        """Replay all 280 real sanitized loop:v1 records from #168 (96), #175 (96), #183 (88)
        in chronological order (preserving all 3 design versions, all 8/10/8 reviews incl. passing rounds,
        real asks/confirms/receipts/rulings/close, and merged PRs) and assert 100% parity with indep_checker."""
        fixture_text = HISTORICAL_FIXTURE_PATH.read_text(encoding="utf-8")
        self.assertEqual(check_no_host_or_model_binding(fixture_text, label=str(HISTORICAL_FIXTURE_PATH)), [])
        self.assertEqual(check_no_host_call_table(fixture_text), [])
        raw_fixture = json.loads(fixture_text)

        expected_meta = {
            168: (96, 3, 8, "e7c94ecd4b73", "33172066fcd2"),
            175: (96, 3, 10, "66741a375291", "19cfcf26a286"),
            183: (88, 3, 8, "4174ad2691f5", "854e363fa739"),
        }

        for issue_num, (exp_records, exp_designs, exp_reviews, exp_dh, exp_th) in expected_meta.items():
            with self.subTest(historical_issue=issue_num):
                raw_entry = raw_fixture[str(issue_num)]
                owner = str(raw_entry["owner"])
                issue_obj = _load_historical_issue_obj(raw_entry)
                self.assertEqual(len(issue_obj["comments"]), exp_records)

                folded = fold_issue(issue_obj, owner)
                self.assertEqual(folded.corrupted, [], f"#{issue_num} corrupted: {folded.corrupted}")
                self.assertEqual(sum(1 for r in folded.records if r.get("kind") == "design"), exp_designs)
                reviews = [r for r in folded.records if r.get("kind") == "review"]
                self.assertEqual(len(reviews), exp_reviews)
                self.assertTrue(all("blocking_items" not in r for r in reviews))
                self.assertEqual((folded.confirmed_design_hash, folded.confirmed_te_hash), (exp_dh, exp_th))

                c_state = checker._Issue(issue_obj["ref"], issue_obj, owner)
                self.assertEqual(c_state.corrupt, [])
                self.assertEqual(checker._design_state(c_state)[1], {"需求设计": exp_dh, "测试期望": exp_th})

                stages = [str(st["id"]) for st in (folded.plan or {}).get("stages", [])]
                self.assertTrue(stages)
                for sid in stages:
                    eng_done = is_unit_done(folded, sid)
                    chk_done = checker._unit_done(c_state, sid)[0]
                    self.assertEqual(eng_done, chk_done, f"#{issue_num} stage {sid}: engine={eng_done} != checker={chk_done}")
                    self.assertTrue(eng_done, f"#{issue_num} stage {sid} expected done")

                actions, waiting = evaluate_issue(folded, {"owner": owner, "repos": [str(raw_entry["repo"])]})
                self.assertIsInstance(actions, list)
                self.assertIsInstance(waiting, list)

                expected_unmerged = {
                    168: {"3.3#1": "xxn971205/xxn-lite-loop#172"},
                    175: {
                        "3.2#1": "xxn971205/xxn-lite-loop#177",
                        "3.4#1": "xxn971205/xxn-lite-loop#180",
                    },
                    183: {"3.1#1": "xxn971205/xxn-lite-loop#184"},
                }[issue_num]
                for ua_key, exp_pr in expected_unmerged.items():
                    pr_info = raw_entry["prs"][ua_key]
                    self.assertEqual(pr_info["pr"], exp_pr)
                    self.assertEqual(pr_info["state"], "closed", f"#{issue_num} {ua_key}")
                    self.assertFalse(pr_info["merged"], f"#{issue_num} {ua_key}")
                    self.assertNotIn(ua_key, folded.merged_prs, f"#{issue_num} {ua_key}")

                if issue_num == 175:
                    expected_merged_175 = {"3.1#1", "3.2#2", "3.3#1", "3.4#2"}
                    self.assertEqual(set(folded.merged_prs.keys()), expected_merged_175)
                    status_175 = build_issue_status(folded, actions, waiting)
                    self.assertEqual(
                        {m["unit_attempt"] for m in status_175["history"]["merged_prs"]},
                        expected_merged_175,
                    )
                    self.assertEqual(status_175["history"]["merge_failures_count"], 2)
                    for uid in ("3.2", "3.4"):
                        att1 = folded.unit_attempts[uid][1]
                        att2 = folded.unit_attempts[uid][2]
                        self.assertIsNotNone(att1.merge_failure, f"#175 {uid}#1 expected merge_failure")
                        self.assertIsNone(_attempt_done_order(folded, uid, att1), f"#175 {uid}#1 must not be done")
                        self.assertIsNotNone(_attempt_done_order(folded, uid, att2), f"#175 {uid}#2 must be done")

    def test_te7_historical_175_merge_failure_mid_slice_replays(self) -> None:
        """Replay #175 at merge:3.2#1:失败 (cid=7720533035) and merge:3.4#1:失败 (cid=7723083502):
        each stage must be incomplete (engine & indep_checker) and emit 开会话 for attempt 2."""
        raw_entry = json.loads(HISTORICAL_FIXTURE_PATH.read_text(encoding="utf-8"))["175"]
        owner = str(raw_entry["owner"])
        cfg = {"owner": owner, "repos": [str(raw_entry["repo"])]}
        slices = (
            ("3.2", 7720533035, "merge:3.2#1:失败", "loopwork/xxn971205+xxn-lite-loop-175-3.2-r2"),
            ("3.4", 7723083502, "merge:3.4#1:失败", "loopwork/xxn971205+xxn-lite-loop-175-3.4-r2"),
        )
        for unit_id, fail_cid, fail_key, exp_branch in slices:
            with self.subTest(unit=unit_id, cid=fail_cid):
                slice_obj = _load_historical_issue_obj(raw_entry, max_comment_id=fail_cid)
                self.assertEqual(slice_obj["comments"][-1]["id"], fail_cid)
                folded = fold_issue(slice_obj, owner)
                c_state = checker._Issue(slice_obj["ref"], slice_obj, owner)
                self.assertEqual(folded.corrupted, [])
                self.assertEqual(c_state.corrupt, [])
                self.assertIn(fail_key, folded.by_key)
                self.assertNotIn(f"{unit_id}#1", folded.merged_prs)
                self.assertFalse(is_unit_done(folded, unit_id))
                self.assertFalse(checker._unit_done(c_state, unit_id)[0])

                actions, _ = evaluate_issue(folded, cfg)
                self.assertEqual(
                    [(a["type"], a.get("session"), a.get("unit"), a.get("attempt")) for a in actions],
                    [("开会话", "阶段", unit_id, 2)],
                )
                self.assertEqual(actions[0]["key"], f"open:{raw_entry['ref']}:{unit_id}#2")
                self.assertEqual(actions[0]["refs"], [fail_key])
                self.assertEqual(actions[0]["branch"], exp_branch)

    def test_te7_synthetic_unasked_direct_confirm_and_legacy_review_boundary(self) -> None:
        """Standalone synthetic boundary: unasked direct dual-switch confirms (`confirm:需求设计:2#1` + `confirm:测试期望:2#1`)
        plus a legacy review without `blocking_items` fold cleanly and match indep_checker."""
        full_h, d_h, t_h = compute_design_hashes(BASE_DESIGN_V1)
        comments: list[dict[str, Any]] = []
        cid = 200

        def _emit(rec: dict[str, Any], body: str = "ok") -> int:
            nonlocal cid
            cid += 1
            full = {"v": 1, "at": "2026-12-10T00:00:00+08:00", "refs": [], "stage": "", **rec}
            comments.append({
                "id": cid,
                "author": OWNER,
                "url": f"https://example.invalid/{REPO}/issues/999#issuecomment-{cid}",
                "body": render_record_comment("合成旧台账边界", full, body),
            })
            return cid

        _emit({
            "kind": "intake", "key": "intake", "by": "搭档",
            "owner": OWNER, "source": "用户", "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        })
        _emit({
            "kind": "plan", "key": "plan:v1", "by": "搭档", "version": 1, "tier": "定型",
            "stages": [
                {"id": "2", "name": "规划", "task": "设计", "done_when": ["C1"]},
                {"id": "3.1", "name": "交付 3.1", "task": "交付", "done_when": ["C1"]},
            ],
            "gates": {"进入需求规划": "自动", "进入阶段交付": "自动"},
            "confirm": {"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "关"},
            "review_limit": 2, "retro": False,
        })
        _emit({"kind": "run", "key": "run:on:1", "by": "搭档", "state": "on"})
        _emit({"kind": "brief", "key": "brief:2#1", "by": "调度", "stage": "2", "attempt": 1, "title": "规划", "session": "阶段", "done_when": ["C1"]})
        _emit({
            "kind": "design", "key": "design:v1", "by": "阶段", "stage": "2", "attempt": 1,
            "refs": ["brief:2#1"], "version": 1, "hash": full_h, "design_hash": d_h, "te_hash": t_h,
            "origin": "design.md", "missing": [],
        })
        _emit({
            "kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
            "refs": ["brief:2#1", "design:v1"], "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _emit({
            "kind": "stopped", "key": "stopped:brief:2#1", "by": "调度", "stage": "2", "attempt": 1,
            "brief": "brief:2#1", "refs": ["brief:2#1", "receipt:2#1"], "reason": "已交回",
        })
        _emit({"kind": "confirm", "key": "confirm:需求设计:2#1", "by": "用户", "stage": "2", "attempt": 1, "decision": "同意", "refs": ["receipt:2#1"]})
        _emit({"kind": "confirm", "key": "confirm:测试期望:2#1", "by": "用户", "stage": "2", "attempt": 1, "decision": "同意", "refs": ["receipt:2#1"]})
        _emit({"kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好", "stage": "3.1", "attempt": 1, "decision": "同意"})
        _emit({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "title": "交付", "session": "阶段", "done_when": ["C1"]})
        _emit({"kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "round": 1, "pass": False, "blocking": 1})
        _emit({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "卡住", "reason": "卡住", "checks": [{"id": "C1", "ok": False, "evidence": "阻塞"}]})
        _emit({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "refs": ["brief:3.1#1", "receipt:3.1#1"], "reason": "已交回"})

        issue_obj: dict[str, Any] = {
            "repo": REPO, "number": 999, "ref": f"{REPO}#999",
            "title": "合成旧台账边界", "body": BASE_DESIGN_V1,
            "state": "open", "labels": ["loop", "loop:阶段交付"],
            "comments": comments, "prs": {}, "merged_prs": {},
        }
        folded = fold_issue(issue_obj, OWNER)
        c_state = checker._Issue(issue_obj["ref"], issue_obj, OWNER)
        self.assertEqual(folded.corrupted, [])
        self.assertEqual(c_state.corrupt, [])
        self.assertTrue(is_unit_done(folded, "2"))
        self.assertTrue(checker._unit_done(c_state, "2")[0])
        self.assertEqual((folded.confirmed_design_hash, folded.confirmed_te_hash), (d_h, t_h))
        self.assertEqual(checker._design_state(c_state)[1], {"需求设计": d_h, "测试期望": t_h})


if __name__ == "__main__":
    unittest.main()
