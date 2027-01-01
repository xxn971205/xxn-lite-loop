from __future__ import annotations

import argparse
import json
import re
from typing import Any

from .config_schema import (
    CONCURRENCY_FIELDS,
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    FOLLOW_FIELDS,
    MODEL_ROLE_GUIDANCE,
    MODEL_ROLE_KEYS,
    PATROL_FIELDS,
    PERSONAL_TOP_LEVEL_KEYS,
    REPO_TOP_LEVEL_KEYS,
    ConcurrencyPreferences,
    EffectivePreferences,
    FollowPreferences,
    PatrolPreferences,
)
from .schema import ValidationError

__all__ = ["cmd_config_template", "render_config_template"]


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if re.search(r"[:#\-\[\]{},&*!?|>'\"%@`\n\r]", text) or text.strip() != text or not text:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def render_config_template(scope: str = "personal") -> str:
    """Render a Chinese-commented config template derived directly from `config_schema.py`."""
    if scope not in {"personal", "repo", "json"}:
        raise ValidationError(f"不支持的模板范围: {scope!r}（可选 personal | repo | json）")

    if scope == "json":
        sample = {
            "forge": "github",
            "host": "github.com",
            "owner": "<你的 GitHub 或 GitLab 账号>",
            "repos": ["<owner>/<repo>"],
            "outbound_redact": "public",
            "groups": {
                "<group>": ["<owner>/<repo>"],
            },
            "repos_config": {
                "<owner>/<repo>": {
                    "forge": "github",
                    "host": "github.com",
                    "owner": "<该仓库所在平台的登录账号>",
                    "local_path": "<本地仓库路径>",
                    "outbound_redact": "public",
                    "required_ci": [],
                    "allow_no_ci": False,
                    "allow_offline": False,
                    "allow_mainline_merge": False,
                    "merge_method": "squash",
                    "default_track": "main",
                    "tracks": {
                        "main": {
                            "base": "main",
                            "test": "test",
                            "release": "main",
                        },
                        "release": {
                            "base": ["release/*"],
                            "default_base": "release/v1",
                            "test": ["test/*"],
                            "default_test": "test/v1",
                            "release": ["release/*"],
                            "default_release": "release/v1",
                        },
                    },
                }
            },
        }
        return json.dumps(sample, ensure_ascii=False, indent=2) + "\n"

    eff = EffectivePreferences()
    patrol = PatrolPreferences()
    follow = FollowPreferences()
    concurrency = ConcurrencyPreferences()

    expected_keys = PERSONAL_TOP_LEVEL_KEYS if scope == "personal" else REPO_TOP_LEVEL_KEYS
    title = (
        "# ~/.xxn-loop/preferences.yaml 个人偏好配置模板（零个人配置即可直接运行，按需启用）"
        if scope == "personal"
        else "# <repo>/.xxn-loop/preferences.yaml 工程偏好配置模板（同字段优先级高于个人偏好，独立工作树缺此文件时回退到主检出）"
    )
    lines: list[str] = [
        title,
        "# 用 loop desktop capabilities --schema desktop.v1 --json 查看字段允许层、默认值和空值含义。",
        "# 用 loop desktop repos --schema desktop.v1 --json 核对登记和覆盖，按需加 --include-ended。",
        "# 用 loop desktop observe --schema desktop.v1 --json 核对当前角色候选、名额和巡检信号。",
        "# 用 loop desktop verification-preview --issue team/app#12 --schema desktop.v1 --json 查看复验，--plan-stdin 只读试算。",
        "# 用 loop desktop issue-read --issue team/app#12 --schema desktop.v1 --json 按登记主仓和单号核对正文与提问。",
        "# 用 loop desktop retro-inventory --schema desktop.v1 --json 对账。同协议 retro-reports 查本机索引，retro-report --plan-sha256 <摘要> 查详情。",
        "# 用 loop desktop config-read --schema desktop.v1 --json 在本机核对逐项来源与提示原文，输出含个人内容。",
        "# 用 loop desktop config-preview --schema desktop.v1 --json 从标准输入读取草稿，试算各工程与新路线，不写文件。",
        "# 确认影响后，将原 edits 与 preview_id 从标准输入传给 loop desktop config-apply --schema desktop.v1 --json。冲突先重算。",
        "# 本机登记用 layer=registration 和 repo 按单仓单独试算与确认。保存不改变单次授权。",
        "# 在所选主检出用 loop desktop init-preview --repo-dir . --schema desktop.v1 --json 只读预览。",
        "# 字段严格与 config_schema.py 同源；未知字段会被 loop config check 拒收。",
        "# 注意：无测试期望禁进阶段交付、Git 只走脚本、先记账再推进、回执验真、设计变更重确认五条底线不可关闭。",
        "",
    ]

    if "confirm" in expected_keys:
        lines.append("# 确认节点开关（可选：开 / 关；阶段 2 统一由「需求设计」一并确认设计与测试期望；合并主分支不可设为关）")
        lines.append("confirm:")
        for node, default_val in DEFAULT_CONFIRM.items():
            lines.append(f"  {node}: {_yaml_scalar(default_val)}")
        lines.append("")

    if "gates" in expected_keys:
        lines.append("# 阶段入口卡点（可选：自动 / 停）")
        lines.append("gates:")
        for gate_name, default_val in DEFAULT_GATES.items():
            lines.append(f"  {gate_name}: {_yaml_scalar(default_val)}")
        lines.append("")

    if "retro" in expected_keys:
        lines.append("# 需求收尾后是否进入阶段 6 采集分析复盘（true / false）")
        lines.append(f"retro: {_yaml_scalar(eff.retro)}")
    if "prod_verify" in expected_keys:
        lines.append("# 是否启用上线后生产验证（true / false）")
        lines.append(f"prod_verify: {_yaml_scalar(eff.prod_verify)}")
    if "review_limit" in expected_keys:
        lines.append("# 单单元最大审稿轮数上限（正整数，null 表示沿用路线默认）")
        lines.append(f"review_limit: {_yaml_scalar(eff.review_limit)}")
    lines.append("")

    if "concurrency" in expected_keys:
        lines.append("# 并发上限仅限个人配置。填正整数，默认 null 表示不限。")
        lines.append("# max_group_mainline_sessions 限制每个工程组或未分组单仓的主线会话数，不能超过全机上限 max_mainline_sessions。")
        lines.append("# max_follow_sessions 单独限制全机跟进会话数。")
        lines.append("concurrency:")
        conc_map = concurrency.to_dict()
        for field_name in sorted(CONCURRENCY_FIELDS):
            lines.append(f"  {field_name}: {_yaml_scalar(conc_map[field_name])}")
        lines.append("")

    if "models" in expected_keys:
        lines.append("# 12 个外环模型槽位 + 1 个可选内环子代理槽位（仅个人配置可声明；未配时按下方规则回退，最终沿用宿主默认）")
        lines.append("# - stage 为阶段会话兜底；intake/planning/delivery/verification/release 按子阶段整槽覆盖 stage")
        lines.append("# - fix/ruling/follow/retro/patrol/scheduler 为独立非阶段角色，绝不回退 stage 或子阶段槽位")
        lines.append("# - 每槽支持 null、单字符串模型名，或非空有序候选池（元素可为字符串或 {model: <模型名>, use: <用途说明>}）")
        lines.append("models:")
        for role_key in MODEL_ROLE_KEYS:
            guide = MODEL_ROLE_GUIDANCE[role_key]
            if role_key == "subagent":
                lines.extend([
                    "  # 可将 subagent: null 替换为以下候选池（去掉注释，填入本机模型名）",
                    "  # subagent:",
                    "  #   - model: <轻量模型>",
                    "  #     use: 大范围只读取证、deslop、清注释扫描和常规黑盒验收",
                    "  #   - model: <强推理模型>",
                    "  #     use: 高危安全和架构深审、阶段 2 设计对抗",
                ])
            lines.append(f"  # {guide['duty']}｜触发：{guide['trigger']}｜搭配：{guide['pairing_hint']}")
            lines.append(f"  {role_key}: null")
        lines.append("")

    if "patrol" in expected_keys:
        lines.append("# 巡检周期、阈值、提醒间隔与 CI 首次上报宽限期（取值范围均由 config_schema.py 校验）：")
        lines.append("# - interval_minutes: 5..120（默认 15）；grace_seconds: >= 0（默认 120）；ci_pending_grace_seconds: 0..3600（默认 300）")
        lines.append("# - context_pct: 1..100（默认 70）；unit_context_pct: 1..100 或 null（默认 null）")
        lines.append("# - max_turns / stale_minutes / bell_reminder_minutes / user_wait_reminder_hours: 均为 >= 1 正整数")
        lines.append("patrol:")
        patrol_map = patrol.to_dict()
        for field_name in sorted(PATROL_FIELDS):
            lines.append(f"  {field_name}: {_yaml_scalar(patrol_map[field_name])}")
        lines.append("")

    if "follow" in expected_keys:
        lines.append("# 群跟进轮询与工作时段（取值范围均由 config_schema.py 校验）：")
        lines.append("# - poll_interval_minutes: >= 1 正整数（默认 15）；workdays_only: true / false（默认 true）")
        lines.append("# - work_hours: 严格 HH:MM-HH:MM（00:00..23:59 且开始早于结束）；readonly_probe_hints: 元素为非空字符串的列表（默认 []）")
        if scope == "personal":
            lines.append("# - mode: native 原生（默认）或 external 外部托管，仅个人可设，下次开始跟进生效")
        lines.append("follow:")
        follow_map = follow.to_dict()
        for field_name in sorted(FOLLOW_FIELDS):
            if scope == "repo" and field_name == "mode":
                continue
            val = follow_map[field_name]
            if isinstance(val, list):
                lines.append(f"  {field_name}: []")
            else:
                lines.append(f"  {field_name}: {_yaml_scalar(val)}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def cmd_config_template(args: argparse.Namespace) -> int:
    scope = str(getattr(args, "scope", "personal"))
    as_json = bool(getattr(args, "json", False))
    content = render_config_template(scope)
    if as_json:
        print(json.dumps({"ok": True, "action": "template", "scope": scope, "content": content}, ensure_ascii=False, indent=2))
    else:
        print(content, end="")
    return 0
