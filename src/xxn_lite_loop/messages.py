"""5.3 Message templates, hints loading, brief/receipt/ruling/bell rendering and validation."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config_layers import apply_plan_defaults
from .config_schema import TIER_PLAN_PRESETS
from .design_convert import load_design_template
from .design_validate import (
    TEMPLATES_REPO_DIR,
    ValidationError,
    check_no_host_call_table,
)
from .forge import now_iso
from .telemetry_metrics import parse_iso_dt_tz
from .paths import active_loop_home, is_delivery_substage, is_fix_batch_unit, is_windows_style_path, unit_to_session_role
from .record_validate import evaluate_reviews_against_limit, validate_receipt_coverage
from .remote_path_guard import assert_rendered_records_no_local_path_leaks, normalize_design_origin
from .retro_report import parse_retro_report_text, validate_retro_report
from .schema import (
    is_valid_pid,
    parse_markdown_frontmatter,
    parse_record_file_content,
    validate_receipt_against_context,
    validate_record,
)

TEMPLATE_NAMES: tuple[str, ...] = ("design", "brief", "receipt", "ruling", "bell", "plan", "confirm", "retro", "follow")
_TEMPLATE_FILENAMES: dict[str, str] = {"retro": "retro.json"}
_BRIEF_UNIT_ATTEMPT_RE = re.compile(r"^(?:[^:\s]+:)?brief:(.+)#([1-9]\d*)$")
COMPACTION_REREAD_CLAUSE = "中途发生上下文压缩须先重读本简报和本阶段记录。"
PRIORITY_DECLARATION = "规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。"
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
    """Load template by name with priority repo > personal > default."""
    if name not in TEMPLATE_NAMES:
        raise ValidationError(f"未知模板名称 {name!r}，允许值：{list(TEMPLATE_NAMES)}")
    if name == "design":
        return load_design_template(repo_dir=repo_dir, loop_home=loop_home)

    filename = _TEMPLATE_FILENAMES.get(name, f"{name}.md")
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
        if resolved in seen:
            return
        try:
            if not path.is_file():
                return
            text = path.read_text(encoding="utf-8").strip()
        except (UnicodeDecodeError, OSError):
            return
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
        ("身份：", "会话身份"),
        ("档位：", "当前路线档位"),
        (PRIORITY_DECLARATION, "四层规则优先级声明"),
        (GLOBAL_YIELD_DECLARATION, "宿主全局个人规则让位声明"),
        ("common.md", "通用方法论"),
        (COMPACTION_REREAD_CLAUSE, "上下文压缩重读条款"),
    ):
        if token not in text:
            errors.append(f"简报缺少必备要素：{label}")

    if "工作目录：" not in text:
        if "仓库：" not in text:
            errors.append("简报缺少必备要素：参与仓库")
        if "loop claim --brief " not in text:
            errors.append("简报缺少必备要素：认领命令")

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


def parse_brief_unit_and_attempt(raw_brief: str | None) -> tuple[str, int, str] | None:
    """Parse `<repo>#<num>:brief:<unit>#<att>` or `brief:<unit>#<att>` into `(unit_id, attempt, local_brief_key)`."""
    if not isinstance(raw_brief, str) or not raw_brief.strip():
        return None
    m = _BRIEF_UNIT_ATTEMPT_RE.fullmatch(raw_brief.strip())
    if not m:
        return None
    unit_id = m.group(1).strip()
    attempt = int(m.group(2))
    if not unit_id:
        return None
    return unit_id, attempt, f"brief:{unit_id}#{attempt}"


def infer_receipt_unit_from_context(
    meta: dict[str, Any],
    *,
    brief_rec: dict[str, Any] | None = None,
    unit_id: str | None = None,
    brief_key: str | None = None,
) -> tuple[str | None, int, str | None, str | None]:
    """Infer `(unit_id, attempt, local_brief_key, error)` with strict priority:
    `brief_rec` > `--unit` > `--brief` > file `stage` > file `unit` > file `refs`.
    Never silently defaults to `"3.1"`."""
    if brief_rec is not None and str(brief_rec.get("stage") or "").strip():
        u = str(brief_rec["stage"]).strip()
        att = int(brief_rec.get("attempt") or 1)
        bkey = str(brief_rec.get("key") or f"brief:{u}#{att}")
        return u, att, bkey, None

    if unit_id is not None and str(unit_id).strip():
        u = str(unit_id).strip()
        att = 1
        bkey = f"brief:{u}#{att}"
        if brief_key is not None and str(brief_key).strip():
            parsed = parse_brief_unit_and_attempt(brief_key)
            if parsed is None:
                return None, 1, None, f"--brief 参数格式非法：{brief_key!r}（应为 <主仓>#<号>:brief:<单元>#<次> 或 brief:<单元>#<次>）"
            if parsed[0] == u:
                att = parsed[1]
                bkey = parsed[2]
        return u, att, bkey, None

    if brief_key is not None and str(brief_key).strip():
        parsed = parse_brief_unit_and_attempt(brief_key)
        if parsed is None:
            return None, 1, None, f"--brief 参数格式非法：{brief_key!r}（应为 <主仓>#<号>:brief:<单元>#<次> 或 brief:<单元>#<次>）"
        return parsed[0], parsed[1], parsed[2], None

    for field_name in ("stage", "unit"):
        raw_val = meta.get(field_name)
        if isinstance(raw_val, (str, int, float)) and not isinstance(raw_val, bool):
            u = str(raw_val).strip()
            if u:
                att = int(meta["attempt"]) if isinstance(meta.get("attempt"), int) and not isinstance(meta.get("attempt"), bool) and meta["attempt"] >= 1 else 1
                return u, att, f"brief:{u}#{att}", None

    raw_refs = meta.get("refs")
    if isinstance(raw_refs, list):
        for ref_item in raw_refs:
            parsed = parse_brief_unit_and_attempt(str(ref_item)) if isinstance(ref_item, str) else None
            if parsed is not None:
                return parsed[0], parsed[1], parsed[2], None

    return (
        None,
        1,
        None,
        "无法识别回执所属阶段/单元：请传入 --unit <单元> 或 --brief <主仓>#<号>:brief:<单元>#<次>，"
        "或在回执文件中标明 stage / unit / refs（禁止静默按 3.1 校验）",
    )


def receipt_bundle_now(reviews: Any) -> str:
    if isinstance(reviews, list) and any(
        isinstance(item, dict) and ("at" in item or "completed_at" in item) for item in reviews
    ):
        return datetime.now(timezone.utc).astimezone().isoformat()
    return now_iso()


def review_timestamp(item: dict[str, Any], bundle_now: str) -> str:
    if "at" in item and "completed_at" in item and item["at"] != item["completed_at"]:
        raise ValidationError("评审 at 与 completed_at 不一致")
    stamp = item.get("at", item.get("completed_at", bundle_now))
    if parse_iso_dt_tz(stamp) is None:
        raise ValidationError("评审 at 必须是带时区的 ISO-8601 时间")
    return stamp


def validate_review_timestamps(
    stamps: Sequence[str], receipt_at: str, *, first_explicit: bool, brief_at: str | None = None,
) -> None:
    if not stamps:
        return
    times = [parse_iso_dt_tz(value) for value in [*stamps, receipt_at]]
    if None in times:
        raise ValidationError("评审和回执 at 必须是带时区的 ISO-8601 时间")
    if brief_at is not None:
        start = parse_iso_dt_tz(brief_at)
        if start is None or start > times[0]:
            raise ValidationError("简报 at 非法或晚于首轮评审")
    if any(a > b for a, b in zip(times, times[1:])):
        raise ValidationError("各轮评审时间必须依次递增或相等，且不晚于回执")
    if first_explicit and len(stamps) >= 2 and times[0] == times[1]:
        raise ValidationError("显式首轮评审时间必须早于第二轮和回执")


@dataclass
class ReceiptInput:
    receipt: dict[str, Any]
    body: str
    reviews: list[tuple[dict[str, Any], str]]
    problems: list[tuple[dict[str, Any], str]]
    explicit_review_timestamps: dict[str, str]
    bundle_now: str
    design_content: str | None
    design_origin: str | None


def preflight_receipt_input(
    md_text: str,
    *,
    brief_rec: dict[str, Any] | None = None,
    unit_id: str | None = None,
    brief_key: str | None = None,
    cwd: str | None = None,
    file_path: str | None = None,
    design_file: str | None = None,
    max_chars: int | None = None,
    detail_link: str | None = None,
    carry_over_rework: bool = False,
    require_evidence: bool = True,
    bundle_clock: Callable[[Any], str] = receipt_bundle_now,
    landed_review_timestamps: dict[str, str] | None = None,
    problem_counts: dict[str, int] | None = None,
    is_late: bool = False,
) -> ReceiptInput:
    """Parse once and check the user-supplied records before attaching online state."""
    errors = check_no_host_call_table(md_text)
    try:
        meta, body = parse_markdown_frontmatter(md_text)
    except ValidationError as exc:
        errors.append(str(exc))
        meta, body = {}, md_text

    if "by" in meta:
        errors.append("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
    if "delivery_pr" in meta:
        errors.append("receipt.delivery_pr 由 Loop 读取平台 PR 填写，不允许手动填写")
    unit, attempt, bkey, error = infer_receipt_unit_from_context(
        meta, brief_rec=brief_rec, unit_id=unit_id, brief_key=brief_key,
    )
    if error:
        errors.append(error)
    if "unit" in meta and str(meta.pop("unit")).strip() != unit:
        errors.append(f"回执文件 unit 与目标简报单元 {unit!r} 不一致")
    role = (brief_rec or {}).get("session") or unit_to_session_role(unit or "")
    design = meta.pop("design", None)
    fm_path = meta.pop("design_file", None)
    reviews_raw = meta.pop("reviews", None)
    problems_raw = meta.pop("problems", None)
    meta.pop("late", None)
    meta.pop("delivery_pr", None)
    now = bundle_clock(reviews_raw)
    common = dict(v=1, by=role, stage=unit, attempt=attempt, refs=[bkey], at=now)
    receipt = {**meta, **common, "kind": "receipt", "key": meta.get("key", f"receipt:{unit}#{attempt}"),
               "at": meta.get("at", now)}
    if is_late:
        receipt["late"] = True

    cwd = cwd or os.getcwd()
    if max_chars is not None:
        if not (detail_link or "").strip():
            errors.append("指定 --max-chars 时必须同时提供非空 --detail-link（5.8）")
        elif isinstance(detail_link, str):
            errors.extend(check_no_host_call_table(detail_link))
    design_content = origin = None
    comments: list[tuple[dict[str, Any], str]] = []
    if design is not None or fm_path is not None or design_file is not None:
        if unit not in ("1", "2"):
            errors.append(f"只有阶段 1/2 的回执允许携带 design / --design-file，当前单元为 {unit!r}（R5-S1）")
        if design_file or fm_path:
            raw = str(design_file or fm_path)
            try:
                design_content = (Path(cwd) / raw).read_text(encoding="utf-8")
                origin = normalize_design_origin(None, file_path=raw, cwd=cwd)
            except (OSError, UnicodeError, ValueError) as exc:
                errors.append(f"无法读取 design_file {raw!r}：{exc}")
        elif isinstance(design, dict) and isinstance(design.get("body"), str) and design["body"].strip():
            design_content = design["body"]
            origin = normalize_design_origin(design.get("origin"), file_path=file_path, cwd=cwd)
        else:
            errors.append("回执 design 字段必须为含非空 body 字符串的对象（R5-S1）")
        if design_content is not None:
            errors.extend(check_no_host_call_table(design_content))
            comments.append(({"kind": "design", "key": "design:v1", "stage": unit, "origin": origin}, ""))

    reviews: list[tuple[dict[str, Any], str]] = []
    explicit: dict[str, str] = {}
    if reviews_raw is not None:
        if not (is_delivery_substage(unit or "") or is_fix_batch_unit(unit or "")):
            errors.append(f"只有交付小阶段（3.x）和修复批次（3.修-B<k>）允许携带 reviews，当前单元为 {unit!r}（R5-S1）")
        if not isinstance(reviews_raw, list):
            errors.append("回执 reviews 必须为列表")
        else:
            for rnd, item in enumerate(reviews_raw, 1):
                if not isinstance(item, dict):
                    errors.append(f"回执 reviews[{rnd - 1}] 必须为对象")
                    continue
                if type(item.get("round")) is not int or item["round"] != rnd:
                    errors.append(f"回执 reviews[{rnd - 1}].round 必须从 1 起连续递增（期望 {rnd}）")
                key = f"review:{unit}#{attempt}-r{rnd}"
                review = {**common, "kind": "review", "key": key, "round": rnd,
                          "pass": item.get("pass"), "blocking": item.get("blocking")}
                if "blocking_items" in item:
                    review["blocking_items"] = item["blocking_items"]
                summary = str(item.get("summary") or f"第 {rnd} 轮代码评审")
                reviews.append((review, summary))
                try:
                    review["at"] = review_timestamp(item, (landed_review_timestamps or {}).get(key, now))
                    if "at" in item or "completed_at" in item:
                        explicit[key] = review["at"]
                    validate_record(review, summary, carry_over_rework=carry_over_rework)
                except ValidationError as exc:
                    errors.append(str(exc))

    problems: list[tuple[dict[str, Any], str]] = []
    if problems_raw is not None:
        if unit != "4":
            errors.append(f"只有阶段 4 的回执允许携带 problems，当前单元为 {unit!r}（R5-S1）")
        if not isinstance(problems_raw, list):
            errors.append("回执 problems 必须为列表")
        else:
            counts = dict(problem_counts or {})
            for i, item in enumerate(problems_raw):
                if not isinstance(item, dict):
                    errors.append(f"回执 problems[{i}] 必须为对象")
                    continue
                pid = item.get("pid")
                if not is_valid_pid(pid):
                    errors.append(f"回执 problems[{i}].pid={pid!r} 非法（5.1/R5-S1）")
                    continue
                counts[pid] = counts.get(pid, 0) + 1
                problem = {**common, "kind": "problem", "key": f"problem:{pid}:{counts[pid]}", "pid": pid,
                           "triage": item.get("triage"), "state": item.get("state"), "baseline": item.get("baseline")}
                if item.get("repro") is not None:
                    problem["repro"] = str(item["repro"])
                for field in ("smoke_repro", "repo"):
                    if field in item:
                        problem[field] = item[field]
                summary = str(item.get("body") or item.get("repro") or f"阶段 4 登记/更新问题 {pid}")
                problems.append((problem, summary))
                try:
                    validate_record(problem, summary)
                except ValidationError as exc:
                    errors.append(str(exc))

    if unit:
        try:
            validate_record(receipt, body, require_receipt_evidence=require_evidence)
            if not is_late:
                validate_receipt_coverage(receipt, brief_rec)
        except ValidationError as exc:
            errors.append(str(exc))

    rendered = {**receipt, "stage": unit or "", "status": str(receipt.get("status", ""))}
    try:
        assert_rendered_records_no_local_path_leaks(
            [*comments, *reviews, *problems, (rendered, body)], design_content=design_content, context="回执",
        )
    except ValidationError as exc:
        errors.append(str(exc))
    if errors:
        raise ValidationError("\n".join(dict.fromkeys(errors)))
    return ReceiptInput(receipt, body, reviews, problems, explicit, now, design_content, origin)


def validate_offline_receipt(
    parsed: ReceiptInput,
    *,
    brief_rec: dict[str, Any] | None = None,
    pending_problems: list[dict[str, Any]] | None = None,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
    review_limit: int | None = None,
) -> None:
    reviews = [r for r, _ in parsed.reviews]
    validate_review_timestamps(
        [r["at"] for r in reviews], parsed.receipt["at"],
        first_explicit=bool(reviews and reviews[0]["key"] in parsed.explicit_review_timestamps),
        brief_at=(brief_rec or {}).get("at"),
    )
    problems = {p["pid"]: p for p in pending_problems or [] if p.get("pid")}
    problems.update({p["pid"]: p for p, _ in parsed.problems})
    pending = [
        p for p in problems.values()
        if p.get("state") != "关闭" and (
            (p.get("triage") == "修" and p.get("state") == "待修") or p.get("triage") in {"有争议", "改设计"}
        )
    ]
    validate_receipt_against_context(
        parsed.receipt, brief_rec, pending, latest_review=reviews[-1] if reviews else latest_review,
        review_limit_hit=review_limit_hit or evaluate_reviews_against_limit(reviews, review_limit)[0],
    )


def validate_receipt_markdown(
    md_text: str,
    *,
    brief_rec: dict[str, Any] | None = None,
    pending_problems: list[dict[str, Any]] | None = None,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
    review_limit: int | None = None,
    unit_id: str | None = None,
    brief_key: str | None = None,
    carry_over_rework: bool = False,
    cwd: str | None = None,
    file_path: str | None = None,
) -> list[str]:
    try:
        parsed = preflight_receipt_input(
            md_text, brief_rec=brief_rec, unit_id=unit_id, brief_key=brief_key,
            carry_over_rework=carry_over_rework, cwd=cwd, file_path=file_path,
        )
        validate_offline_receipt(
            parsed, brief_rec=brief_rec, pending_problems=pending_problems, latest_review=latest_review,
            review_limit_hit=review_limit_hit, review_limit=review_limit,
        )
    except ValidationError as exc:
        return str(exc).splitlines()
    return []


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
        "at": now_iso(),
        **meta,
    }
    try:
        validate_record(rul_rec, body)
        assert_rendered_records_no_local_path_leaks([(rul_rec, body)], context="裁决")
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


def validate_plan_input(raw_text: str) -> list[str]:
    """Check plan input offline. Track defaults and membership require the issue at write time."""
    errors = check_no_host_call_table(raw_text)
    try:
        meta, body = parse_record_file_content(raw_text)
    except ValidationError as exc:
        return errors + [str(exc)]
    if "by" in meta:
        errors.append("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
        return errors
    raw_tier = meta.get("tier")
    effective_meta = (
        apply_plan_defaults(meta, tier=raw_tier)
        if isinstance(raw_tier, str) and raw_tier in TIER_PLAN_PRESETS
        else meta
    )
    ver = effective_meta.get("version")
    default_key = f"plan:v{ver}" if isinstance(ver, int) and not isinstance(ver, bool) else "plan:v1"
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "plan",
        "key": effective_meta.get("key") or default_key,
        "by": "搭档",
        "stage": "",
        "refs": effective_meta.get("refs") if isinstance(effective_meta.get("refs"), list) else [],
        "at": now_iso(),
        **effective_meta,
    }
    try:
        validate_record(rec, body)
    except ValidationError as exc:
        errors.append(str(exc))
    return errors


def validate_confirm_input(raw_text: str) -> list[str]:
    """Validate a `confirm` record file (YAML frontmatter or pure JSON object) offline."""
    errors = check_no_host_call_table(raw_text)
    try:
        meta, body = parse_record_file_content(raw_text)
    except ValidationError as exc:
        return errors + [str(exc)]
    if "by" in meta:
        errors.append("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")
        return errors
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "confirm",
        "key": meta.get("key") or "confirm:offline",
        "by": "用户",
        "stage": meta.get("stage") if isinstance(meta.get("stage"), str) else "",
        "refs": meta.get("refs") if isinstance(meta.get("refs"), list) else [],
        "at": now_iso(),
        **meta,
    }
    try:
        validate_record(rec, body)
    except ValidationError as exc:
        errors.append(str(exc))
    return errors


def validate_retro_input(raw_text: str, *, suffix: str = ".json") -> list[str]:
    """Validate a `retro:v1` retrospective report (JSON or Markdown) offline."""
    errors = check_no_host_call_table(raw_text)
    try:
        parsed = parse_retro_report_text(raw_text, suffix=suffix)
    except ValueError as exc:
        return errors + [str(exc)]
    res = validate_retro_report(parsed, require_scientific_sections=True)
    for err in res.errors:
        if err not in errors:
            errors.append(err)
    return errors
