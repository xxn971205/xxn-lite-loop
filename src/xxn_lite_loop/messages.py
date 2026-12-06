"""5.3 Message templates, hints loading, brief/receipt/ruling/bell rendering and validation."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .design_doc import (
    TEMPLATES_REPO_DIR,
    ValidationError,
    _is_placeholder,
    check_no_host_call_table,
    load_design_template,
)
from .schema import (
    active_loop_home,
    is_delivery_substage,
    is_fix_batch_unit,
    is_valid_pid,
    is_windows_style_path,
    parse_markdown_frontmatter,
    unit_to_session_role,
    validate_receipt_against_context,
    validate_record,
)

TEMPLATE_NAMES: tuple[str, ...] = ("design", "brief", "receipt", "ruling", "bell")
COMPACTION_REREAD_CLAUSE = "中途发生上下文压缩须先重读本简报和本阶段记录。"
PRIORITY_DECLARATION = "规则优先级（四层）：Loop 规范 > 工程规范 > 个人方法论 > Loop 默认方法论。"
GLOBAL_YIELD_DECLARATION = "全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准"

_BELL_LINE_RE = re.compile(r"^【Loop】(?P<obj>[^：\n]+)：(?P<event>.+?)，见\s+(?P<link>\S+)")
_BELL_LINK_TOKEN_RE = re.compile(
    r"^(?:"
    r"https?://[^/\s（）()]+(?:/[^\s（）()]*)?"
    r"|<[^<>\s]+>"
    r"|\{[^{}\s]+\}"
    r"|#[A-Za-z0-9._-]+"
    r"|[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+#[1-9]\d*(?:#[A-Za-z0-9._-]+)?"
    r")$",
    re.IGNORECASE,
)


def _safe_loop_home_path(loop_home: str | Path | None) -> Path | None:
    if loop_home is not None:
        raw = str(loop_home)
        if not raw or (os.name != "nt" and is_windows_style_path(raw)):
            return None
        return Path(raw)
    try:
        home_str = active_loop_home()
        if home_str and not (os.name != "nt" and is_windows_style_path(home_str)):
            return Path(home_str)
    except ValueError:
        return None
    return None


def load_template(
    name: str,
    *,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
) -> dict[str, Any]:
    """Load template by name (`design`/`brief`/`receipt`/`ruling`/`bell`) with priority repo > personal > default."""
    if name not in TEMPLATE_NAMES:
        raise ValidationError(f"未知模板名称 {name!r}，允许值：{list(TEMPLATE_NAMES)}")
    if name == "design":
        return load_design_template(repo_dir=repo_dir, loop_home=loop_home)

    filename = f"{name}.md"
    candidates: list[tuple[str, Path]] = []
    if repo_dir is not None:
        candidates.append(("仓库", Path(repo_dir) / ".xxn-loop" / "templates" / filename))
    home_path = _safe_loop_home_path(loop_home)
    if home_path is not None:
        candidates.append(("个人", home_path / "templates" / filename))
    candidates.append(("默认", TEMPLATES_REPO_DIR / filename))

    for source, path in candidates:
        if path.is_file():
            content = path.read_text(encoding="utf-8")
            host_errs = check_no_host_call_table(content)
            if host_errs:
                raise ValidationError(f"模板 {path} 未通过校验：" + "；".join(host_errs))
            return {
                "name": name,
                "source": source,
                "path": str(path),
                "content": content,
            }
    raise ValidationError(f"未找到默认模板：{TEMPLATES_REPO_DIR / filename}")


def load_hints(
    *,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
) -> list[dict[str, str]]:
    """Load optional `hints.md` from repo (`.xxn-loop/hints.md`) and personal `<loop_home>/hints.md`.
    Silently returns `[]` under zero personal config."""
    entries: list[dict[str, str]] = []
    seen: set[Path] = set()

    def _try_add(source: str, path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen or not path.is_file():
            return
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return
        seen.add(resolved)
        entries.append({"source": source, "path": str(path), "content": text})

    if repo_dir is not None:
        _try_add("仓库", Path(repo_dir) / ".xxn-loop" / "hints.md")
    home_path = _safe_loop_home_path(loop_home)
    if home_path is not None:
        _try_add("个人", home_path / "hints.md")
    return entries


def _single_line(val: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(val or "")).strip()


def render_bell_message(
    issue_title: str,
    unit_id: str,
    event: str,
    url: str = "<记录链接>",
) -> str:
    """5.3: Single-line short bell notification with event name, Git link, and read-Git-first hint."""
    title_clean = _single_line(issue_title)
    unit_clean = _single_line(unit_id)
    event_clean = _single_line(event)
    url_clean = _single_line(url)
    if not title_clean:
        obj = "Loop"
    elif unit_clean:
        obj = f"{title_clean}·{unit_clean}"
    else:
        obj = title_clean
    if url_clean:
        return f"【Loop】{obj}：{event_clean}，见 {url_clean}（请先读 Git 再行动）"
    return f"【Loop】{obj}：{event_clean}（请先读 Git 再行动）"


def validate_bell_message(text: str) -> list[str]:
    """Validate 5.3 single-line bell notification format and no-host-call-table rule."""
    errors: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["门铃消息不能为空"]
    if "\n" in text or "\r" in text:
        errors.append("门铃消息必须为单行短通知，禁止换行")
    stripped = text.strip()
    m = _BELL_LINE_RE.match(stripped)
    if not m:
        errors.append("门铃消息必须符合 `【Loop】<对象>：<事件>，见 <链接>（请先读 Git 再行动）` 格式")
    else:
        if not m.group("event").strip():
            errors.append("门铃消息事件名不能为空")
        link_token = re.split(r"[（(]", m.group("link"), maxsplit=1)[0].strip()
        if not link_token:
            errors.append("门铃消息必须包含 Git 链接或链接占位符")
        elif not _BELL_LINK_TOKEN_RE.fullmatch(link_token):
            errors.append(
                f"门铃消息链接格式非法：{link_token!r}（须为 URL、模板占位符 <...>/{{...}} 或 Git 引用/锚点 #.../owner/repo#n）"
            )
    if "请先读 Git" not in stripped and "先读 Git" not in stripped:
        errors.append("门铃消息必须包含「请先读 Git 再行动」提示")
    errors.extend(check_no_host_call_table(stripped))
    return errors


def validate_brief_text(text: str, *, session: str, unit_id: str) -> list[str]:
    """Validate rendered brief covers all 5.3 mandatory items, priority/yield clauses, compaction re-read, and no host call table."""
    errors: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["简报内容不能为空"]

    errors.extend(check_no_host_call_table(text))

    for token, label in (
        ("需求：", "需求编号"),
        ("简报：", "简报全限定键"),
        ("工作目录：", "工作目录"),
        ("身份：", "会话身份"),
        ("档位：", "当前路线档位"),
        (PRIORITY_DECLARATION, "四层规则优先级声明"),
        (GLOBAL_YIELD_DECLARATION, "宿主全局个人规则让位声明"),
        ("通用.md", "通用方法论"),
        (COMPACTION_REREAD_CLAUSE, "上下文压缩重读条款"),
    ):
        if token not in text:
            errors.append(f"简报缺少必备要素：{label}")

    if session == "裁决":
        if "要裁的事：" not in text:
            errors.append("裁决简报缺少「要裁的事」")
        if "授权范围：" not in text:
            errors.append("裁决简报缺少「授权范围」")
        if "loop ruling --brief " not in text:
            errors.append("裁决简报缺少 `loop ruling --brief` 交回命令")
    elif session == "跟进":
        if "任务：" not in text:
            errors.append("跟进简报缺少「任务」")
        if "loop record follow --issue " not in text:
            errors.append("跟进简报缺少 `loop record follow --issue` 记账命令")
    else:
        if "任务：" not in text:
            errors.append("工作会话简报缺少「任务」")
        if "完成判定：" not in text:
            errors.append("工作会话简报缺少「完成判定」")
        if "设计版本" not in text:
            errors.append("工作会话简报缺少「设计版本」依据")
        if "边界：" not in text or "只走 loop 脚本" not in text or "子代理不写 Git" not in text:
            errors.append("工作会话简报缺少完整「边界」条款")
        if "loop receipt --brief " not in text:
            errors.append("工作会话简报缺少 `loop receipt --brief` 交回命令")
        if (is_delivery_substage(unit_id) or is_fix_batch_unit(unit_id)) and "分支：" not in text and "干活分支：" not in text:
            errors.append("交付小阶段或修复批次简报缺少干活分支信息")
        if is_fix_batch_unit(unit_id) and "冻结待修问题清单" not in text:
            errors.append("修复批次简报缺少「冻结待修问题清单」")

    return errors


def _done_when_ids(done_when: Sequence[Any] | None) -> list[tuple[str, str]]:
    items = list(done_when or ["完成本单元核心交付与自验"])
    out: list[tuple[str, str]] = []
    for idx, item in enumerate(items, start=1):
        if isinstance(item, dict):
            cid = str(item.get("id") or f"C{idx}")
            text = str(item.get("text") or item.get("desc") or cid)
        else:
            cid = f"C{idx}"
            text = str(item)
        out.append((cid, text))
    return out


def render_receipt_template(
    unit_id: str,
    *,
    done_when: Sequence[Any] | None = None,
    problems: Sequence[str] | None = None,
    status: str = "完成",
) -> str:
    """Render a valid 5.3 receipt markdown template ready to fill and submit."""
    if status not in {"完成", "卡住", "待确认"}:
        raise ValidationError(f"回执状态非法：{status!r}，只能是 完成 / 卡住 / 待确认")
    dw_pairs = _done_when_ids(done_when)
    lines: list[str] = ["---", f"status: {status}"]

    if status == "卡住":
        lines.append("reason: 卡住")
    elif status == "待确认":
        lines.append('question: "请确认下一步处理方式"')
        lines.append("options:")
        lines.append('  - "方案 A"')
        lines.append('  - "方案 B"')
        lines.append("after_confirm: 继续")

    if status == "完成" and unit_id == "4":
        lines.append("result: 通过")

    lines.append("checks:")
    chk_ok = "true" if status == "完成" else "false"
    for cid, ctext in dw_pairs:
        ev = f"已核验：{ctext}" if status == "完成" else f"尚未完成：{ctext}"
        lines.append(f"  - id: {cid}")
        lines.append(f"    ok: {chk_ok}")
        lines.append(f"    evidence: {json.dumps(ev, ensure_ascii=False)}")

    if is_fix_batch_unit(unit_id):
        pids = [str(p) for p in (problems or ["P1"]) if str(p).strip()]
        lines.append("fixes:")
        fix_val = "修好" if status == "完成" else "没修好"
        for pid in pids:
            lines.append(f"  {pid}: {fix_val}")

    if is_delivery_substage(unit_id) or is_fix_batch_unit(unit_id):
        lines.append("reviews:")
        lines.append("  - round: 1")
        lines.append(f"    pass: {'true' if status == '完成' else 'false'}")
        lines.append(f"    blocking: {0 if status == '完成' else 1}")
        lines.append('    summary: "独立评审结论摘要"')

    lines.append("---")
    lines.append("")
    if status == "卡住":
        lines.append("写明已尝试的方案、复现现象与当前阻塞点。")
    else:
        lines.append("补充交付摘要、关键命令输出或产物链接（严禁写自动关单关键词）。")
    return "\n".join(lines) + "\n"


def validate_receipt_markdown(
    md_text: str,
    *,
    brief_rec: dict[str, Any] | None = None,
    pending_problems: list[dict[str, Any]] | None = None,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
    unit_id: str | None = None,
) -> list[str]:
    """Validate a receipt markdown file offline reusing schema.py single-source validation."""
    errors = check_no_host_call_table(md_text)
    try:
        meta, body = parse_markdown_frontmatter(md_text)
    except ValidationError as exc:
        return errors + [str(exc)]

    if "by" in meta:
        errors.append("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
        return errors

    eff_unit = str((brief_rec or {}).get("stage") or unit_id or "3.1")
    eff_attempt = int((brief_rec or {}).get("attempt") or 1)
    eff_brief_key = str((brief_rec or {}).get("key") or f"brief:{eff_unit}#{eff_attempt}")
    eff_role = str((brief_rec or {}).get("session") or unit_to_session_role(eff_unit))

    core = dict(meta)
    design_obj = core.pop("design", None)
    design_file_fm = core.pop("design_file", None)
    reviews_raw = core.pop("reviews", None)
    problems_raw = core.pop("problems", None)

    has_design = design_obj is not None or design_file_fm is not None
    if has_design and eff_unit not in {"1", "2"}:
        errors.append(f"只有阶段 1/2 的回执允许携带 design / design_file，当前单元为 {eff_unit!r}")
    elif design_obj is not None:
        if not isinstance(design_obj, dict) or not isinstance(design_obj.get("body"), str) or not design_obj["body"].strip():
            errors.append("回执 design 字段必须为含非空 body 字符串的对象")

    eff_latest_review = latest_review
    if reviews_raw is not None:
        if not (is_delivery_substage(eff_unit) or is_fix_batch_unit(eff_unit)):
            errors.append(f"只有交付小阶段（3.x）和修复批次允许携带 reviews，当前单元为 {eff_unit!r}")
        elif not isinstance(reviews_raw, list):
            errors.append("回执 reviews 必须为列表")
        else:
            for idx_r, item in enumerate(reviews_raw, start=1):
                if not isinstance(item, dict):
                    errors.append(f"回执 reviews[{idx_r - 1}] 必须为对象")
                    continue
                if item.get("round") != idx_r or isinstance(item.get("round"), bool):
                    errors.append(f"回执 reviews[{idx_r - 1}].round 必须从 1 起连续递增（期望 {idx_r}）")
                r_rec = {
                    "v": 1,
                    "kind": "review",
                    "key": f"review:{eff_unit}#{eff_attempt}-r{idx_r}",
                    "by": eff_role,
                    "stage": eff_unit,
                    "attempt": eff_attempt,
                    "refs": [eff_brief_key],
                    "round": item.get("round"),
                    "pass": item.get("pass"),
                    "blocking": item.get("blocking"),
                    "at": "2026-01-01T00:00:00+00:00",
                }
                try:
                    validate_record(r_rec, str(item.get("summary") or "review"))
                except ValidationError as exc:
                    errors.append(str(exc))
            if eff_latest_review is None and reviews_raw and isinstance(reviews_raw[-1], dict):
                eff_latest_review = reviews_raw[-1]

    eff_probs: dict[str, tuple[Any, Any]] = {}
    for p in pending_problems or []:
        if isinstance(p, dict) and p.get("pid"):
            eff_probs[str(p["pid"])] = (p.get("triage"), p.get("state"))
    if problems_raw is not None:
        if eff_unit != "4":
            errors.append(f"只有阶段 4 的回执允许携带 problems，当前单元为 {eff_unit!r}")
        elif not isinstance(problems_raw, list):
            errors.append("回执 problems 必须为列表")
        else:
            for idx_p, item in enumerate(problems_raw):
                if not isinstance(item, dict):
                    errors.append(f"回执 problems[{idx_p}] 必须为对象")
                    continue
                pid = item.get("pid")
                if not is_valid_pid(pid):
                    errors.append(f"回执 problems[{idx_p}].pid={pid!r} 非法")
                    continue
                p_rec: dict[str, Any] = {
                    "v": 1,
                    "kind": "problem",
                    "key": f"problem:{pid}:{idx_p + 1}",
                    "by": eff_role,
                    "stage": "4",
                    "attempt": eff_attempt,
                    "refs": [eff_brief_key],
                    "pid": pid,
                    "triage": item.get("triage"),
                    "state": item.get("state"),
                    "baseline": item.get("baseline"),
                    "at": "2026-01-01T00:00:00+00:00",
                }
                if item.get("repro") is not None:
                    p_rec["repro"] = str(item["repro"])
                try:
                    validate_record(p_rec, str(item.get("body") or item.get("repro") or pid))
                except ValidationError as exc:
                    errors.append(str(exc))
                eff_probs[str(pid)] = (item.get("triage"), item.get("state"))
    eff_pending: list[dict[str, Any]] = [
        {"pid": pid, "triage": tr, "state": st}
        for pid, (tr, st) in sorted(eff_probs.items())
        if st != "关闭" and ((tr == "修" and st == "待修") or tr in {"有争议", "改设计"})
    ]

    is_completing = core.get("status") == "完成" or (
        core.get("status") == "待确认" and core.get("after_confirm") == "完成"
    )
    if is_completing:
        checks_val = core.get("checks")
        if isinstance(checks_val, list):
            for idx_c, chk in enumerate(checks_val):
                if isinstance(chk, dict):
                    cid = chk.get("id") or f"checks[{idx_c}]"
                    ev = chk.get("evidence")
                    if not isinstance(ev, str) or not ev.strip() or _is_placeholder(ev):
                        errors.append(f"回执 {cid} 的 evidence 不能为空或占位符：{ev!r}")
        if is_delivery_substage(eff_unit) or is_fix_batch_unit(eff_unit):
            has_reviews = isinstance(reviews_raw, list) and len(reviews_raw) > 0
            if eff_latest_review is None and not has_reviews:
                errors.append(
                    f"交付小阶段/修复批次（{eff_unit}）提交完成回执时必须附带非空 reviews 评审结论或已有评审记录"
                )

    rcpt_rec: dict[str, Any] = {
        "v": 1,
        "kind": "receipt",
        "key": f"receipt:{eff_unit}#{eff_attempt}",
        "by": eff_role,
        "stage": eff_unit,
        "attempt": eff_attempt,
        "refs": [eff_brief_key],
        "at": "2026-01-01T00:00:00+00:00",
        **core,
    }
    try:
        validate_record(rcpt_rec, body)
        validate_receipt_against_context(
            rcpt_rec,
            brief_rec,
            eff_pending,
            latest_review=eff_latest_review,
            review_limit_hit=review_limit_hit,
        )
    except ValidationError as exc:
        errors.append(str(exc))

    return errors


def render_ruling_template(
    ruling_unit_id: str,
    *,
    allowed_outcomes: Sequence[str] | None = None,
    ask_options: Sequence[str] | None = None,
) -> str:
    """Render a valid 5.3 ruling markdown template respecting allowed_outcomes & ask_options."""
    allowed = list(allowed_outcomes or ["返工", "放行", "改计划", "超出授权"])
    default_outcome = allowed[0] if allowed else "超出授权"
    lines: list[str] = [
        "---",
        f"outcome: {default_outcome}",
        f'instructions: "针对 {ruling_unit_id} 的裁决指令与下一步动作说明"',
    ]
    if default_outcome == "问题分诊":
        lines.append("triage:")
        lines.append("  P1: 修")
    if default_outcome == "超出授权" and ask_options:
        lines.append(f"recommendation: {json.dumps(str(ask_options[0]), ensure_ascii=False)}")
    lines.append("---")
    lines.append("")
    lines.append("写明裁决事实依据与参考的 Git 记录。")
    return "\n".join(lines) + "\n"


def validate_ruling_markdown(
    md_text: str,
    *,
    allowed_outcomes: Sequence[str] | None = None,
    ask_options: Sequence[str] | None = None,
    target_pid: str | None = None,
    ruling_unit_id: str = "裁决:demo",
) -> list[str]:
    """Validate a ruling markdown file offline reusing schema.py single-source validation."""
    errors = check_no_host_call_table(md_text)
    try:
        meta, body = parse_markdown_frontmatter(md_text)
    except ValidationError as exc:
        return errors + [str(exc)]

    if "by" in meta:
        errors.append("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
        return errors

    eff_unit = ruling_unit_id if ruling_unit_id.startswith("裁决:") else f"裁决:{ruling_unit_id}"
    rul_rec: dict[str, Any] = {
        "v": 1,
        "kind": "ruling",
        "key": f"ruling:{eff_unit}#1",
        "by": "裁决",
        "stage": eff_unit,
        "attempt": 1,
        "refs": [f"brief:{eff_unit}#1"],
        "at": "2026-01-01T00:00:00+00:00",
        **meta,
    }
    try:
        validate_record(rul_rec, body)
    except ValidationError as exc:
        errors.append(str(exc))
        return errors

    outcome = rul_rec.get("outcome")
    if allowed_outcomes is not None and outcome not in set(allowed_outcomes):
        errors.append(f"裁决结论 outcome={outcome!r} 超出本次授权范围 {sorted(set(allowed_outcomes))}（I3）")

    if outcome == "超出授权" and rul_rec.get("recommendation") and ask_options is not None:
        if rul_rec["recommendation"] not in set(ask_options):
            errors.append(f"recommendation={rul_rec['recommendation']!r} 不在固定选项 {list(ask_options)} 内（I3）")

    if outcome == "问题分诊" and target_pid:
        triage = rul_rec.get("triage") or {}
        if target_pid not in triage:
            errors.append(f"问题分诊必须覆盖触发问题 {target_pid}（收到 {sorted(triage.keys())}）")

    return errors
