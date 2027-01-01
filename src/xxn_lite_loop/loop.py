#!/usr/bin/env python3
"""Thin CLI entrypoint for xxn-lite-loop (aligned to ch5-r5 / Blueprint §3.1)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import lru_cache
from typing import Any

from . import __version__

__all__ = ["build_parser", "main"]


class _TrackExplicitAction(argparse.Action):
    """Store option value while recording that the user explicitly passed the flag on argv."""

    def __init__(self, option_strings: list[str], dest: str, *, flag_attr: str, **kwargs: Any) -> None:
        self._flag_attr = flag_attr
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)
        setattr(namespace, self._flag_attr, True)


def _patrol_epilog() -> str:
    from .patrol_probe import format_patrol_prescreen_contract_text

    return (
        "传入宿主中立会话快照（--host-sessions 为全局选项，也可通过 XXN_LOOP_HOST_SESSIONS 指定）：\n"
        "  loop --host-sessions /path/to/host-sessions.json patrol [--dry-run] [--issue <仓#号>]\n\n"
        "中性会话快照 JSON 示例（updated_at 须带时区且在 max_age_seconds 有效期内；state 仅取 running 或 exited）：\n"
        '  {"v": 1, "trusted": true, "updated_at": "2026-12-01T10:15:00+08:00", "max_age_seconds": 300, '
        '"sessions": {"owner/repo#1:brief:3.1#1": {"state": "running", "last_activity_at": "2026-12-01T10:15:00+08:00"}}}\n\n'
        "暂停时，在途会话退出或缺失只报 paused_suspended，不据此记失联。恢复后给原会话 grace_seconds 续跑。\n\n"
        "批量查全部开放单及水位前 10 分钟起的结单变更，另查本机未结事项。历史单仅改标签可能不更新时间，用 --issue 强制复核。\n"
        + format_patrol_prescreen_contract_text()
    )


class _PatrolHelpFormatter(argparse.RawDescriptionHelpFormatter):
    def add_text(self, text):
        super().add_text(text() if callable(text) else text)


class _LoopParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        tokens = list(sys.argv[1:] if args is None else args)
        if "--group" not in self._option_string_actions and not any(
            isinstance(action, argparse._SubParsersAction) or action.nargs == argparse.REMAINDER
            for action in self._actions
        ):
            for token in tokens:
                if token == "--":
                    break
                if token.partition("=")[0] == "--group":
                    self.error("请先用 loop next --group <组名> --json 选择动作，执行单需求动作时去掉 --group")
        return super().parse_known_args(tokens, namespace)


class _PrCreateParser(_LoopParser):
    def parse_known_args(self, args=None, namespace=None):
        tokens = list(sys.argv[1:] if args is None else args)
        for i, token in enumerate(tokens[:-1]):
            if token == "--body":
                value = tokens[i + 1]
                if value.startswith("-") and value not in self._option_string_actions:
                    tokens[i:i + 2] = ["--body=" + value]
                break
        return super().parse_known_args(tokens, namespace)


def _path_defaults() -> tuple[str, str]:
    return os.environ.get("LOOP_STORE", ".fake-forge.json"), os.environ.get("LOOP_CONFIG", ".loop-config.json")


def build_parser() -> argparse.ArgumentParser:
    return _build_parser(*_path_defaults())


def _add_receipt_design_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--design-file", help="阶段 1、2 随回执附设计时优先传文件，避免 YAML 多行缩进错误",
    )
    parser.add_argument("--max-chars", type=int, help="超长设计正文分拆上限，须同时提供 --detail-link")
    parser.add_argument("--detail-link", help="分拆后指向详细设计的链接")
    parser.add_argument("--companion-out", help="伴随文档输出路径，离线校验仅检查路径，不写文件")


def _build_parser(store: str, config: str) -> argparse.ArgumentParser:
    p = _LoopParser(
        prog="loop",
        description="xxn-lite-loop CLI",
        epilog="首次使用或不知道下一步：运行 loop help（只读向导）。外发敏感词拦截见 loop config --help。",
        allow_abbrev=False,
    )
    p.set_defaults(_store_explicit=False, _config_explicit=False)
    p.add_argument("--version", action="version", version=f"xxn-lite-loop {__version__}")
    p.add_argument(
        "--forge",
        default=None,
        choices=["auto", "fake", "github", "gitlab"],
        help="Forge backend mode (auto|fake|github|gitlab); overrides LOOP_FORGE and config.forge",
    )
    p.add_argument(
        "--store",
        action=_TrackExplicitAction,
        flag_attr="_store_explicit",
        default=store,
    )
    p.add_argument(
        "--config",
        action=_TrackExplicitAction,
        flag_attr="_config_explicit",
        default=config,
    )
    p.add_argument(
        "--host-sessions",
        dest="host_sessions",
        default=None,
        help="全局选项（须写在子命令之前，如 `loop --host-sessions <快照.json> help|patrol`）：中性宿主会话 JSON 快照路径（覆盖 XXN_LOOP_HOST_SESSIONS）",
    )
    p.add_argument(
        "--host-terminate-cmd",
        dest="host_terminate_cmd",
        default=None,
        help="Host-neutral H9 session termination command (overrides XXN_LOOP_HOST_TERMINATE_CMD)",
    )
    from .desktop_protocol import register_commands

    sub = p.add_subparsers(dest="cmd", required=True)
    register_commands(sub)

    def _add_sub(parent_sub: Any, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("allow_abbrev", False)
        return parent_sub.add_parser(name, **kwargs)

    p_new = _add_sub(
        sub,
        "new",
        description="由搭档新建需求单并落账初始 intake（--file 为需求说明或 6 节设计文档，模板见 loop template design）",
    )
    p_new.add_argument("--repo", required=True, help="主仓库标识（如 owner/repo）")
    p_new.add_argument("--title", required=True, help="需求单标题")
    p_new.add_argument("--file", required=True, help="需求说明或设计文档 Markdown 路径（见 loop template design）")
    p_new.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_rec = _add_sub(
        sub,
        "record",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "写入 Loop 结构化记录（--file 同时支持 YAML frontmatter 与纯 JSON 对象；结构化字段须通过 --file 传入，--body 仅设置或覆盖说明正文）。\n\n"
            "受支持的直接写入 kind（按角色权限）：\n"
            "  - 搭档：intake / plan / run / confirm / follow / problem\n"
            "  - 调度（配合 --action <动作key>）：ask / confirm / bell / follow\n"
            "  - 巡检：patrol\n"
            "  - 跟进会话：follow。仅开始可指定 mode（native / external），缺省取个人 follow.mode 或 native。外部新承诺必带 msg_id。\n\n"
            "专用子命令（禁止直接调用 loop record 写入）：\n"
            "  - design -> `loop design --issue <仓#号> --file <设计.md>`\n"
            "  - receipt（含 review 逐轮审稿结论 reviews，delivery_pr 自动读取平台 PR）-> `loop receipt --brief <简报key> --file <回执.md>`\n"
            "  - ruling -> `loop ruling --brief <简报key> --file <裁决.md>`\n"
            "  - retro -> `loop retro <metrics|validate|redact|apply|notes>`（模板见 `loop template retro`）\n"
            "  - stopped -> `loop stop --action <动作key>`\n"
            "  - brief / claim / merge / void / close -> 对应同名子命令"
        ),
        epilog=(
            "常用示例：\n"
            "  1) 需求开工（run，纯 JSON 文件 run-on.json）：\n"
            '     {"state": "on", "body": "确认路线，开始推进"}\n'
            "     loop record run --issue <仓#号> --file run-on.json --json\n"
            "     （或用 --body 覆盖说明：loop record run --issue <仓#号> --file run-on.json --body \"确认开工\" --json）\n"
            "     暂停后重新开工时，若返回 resumable_briefs，按列表中的全限定简报键优先唤醒原会话。\n"
            "  2) 需求暂停（run，纯 JSON 文件 run-off.json 或 YAML frontmatter `---\\nstate: off\\n---`）：\n"
            '     {"state": "off", "body": "暂停推进"}\n'
            "     loop record run --issue <仓#号> --file run-off.json --json\n"
            "  3) 推进路线与确认答复：\n"
            "     loop record plan --issue <仓#号> --file plan.md --json\n"
            "     loop record confirm --issue <仓#号> --key confirm:<ask本地key> --refs <ask本地key> --file confirm.md --json\n\n"
            "查看与离线校验模板：loop template <plan|confirm|receipt|ruling|retro> [--validate --file <路径>]"
        ),
    )
    p_rec.add_argument("kind", help="记录类型（搭档：intake|plan|run|confirm|follow|problem；调度 --action：ask|confirm|bell|follow；巡检：patrol）")
    p_rec.add_argument("--issue", help="全限定需求号（如 owner/repo#1）")
    p_rec.add_argument("--action", help="调度动作 key（来自 loop next --json，适用于 ask/confirm/bell/follow）")
    p_rec.add_argument("--file", help="记录文件路径，支持 YAML frontmatter（---）或纯 JSON 对象（{...}）；可运行 loop template plan|confirm 获取示例")
    p_rec.add_argument("--body", help="可选说明正文（覆盖 --file 正文；不解析结构化字段，如 run 的 state 仍须通过 --file 传入）")
    p_rec.add_argument("--key")
    p_rec.add_argument("--stage")
    p_rec.add_argument("--attempt", type=int)
    p_rec.add_argument("--refs", help="逗号分隔的本地记录键。待您裁决已答改计划或回需求规划时，plan 须引用提示的 ask:待您裁决:… 键并立即生效。回需求规划须 redo 含 2、4 且阶段 2 在 4 前")
    p_rec.add_argument("--repo-dir", dest="repo_dir")
    p_rec.add_argument("--claim", help="外部跟进在受管目录传完整 fq_claim_id，含纯拉取。只读查水位免传")
    p_rec.add_argument("--no-apply-preferences", dest="no_apply_preferences", action="store_true")
    p_rec.add_argument("--json", action="store_true", help="Output structured JSON including wakeup signals")

    p_rcpt = _add_sub(
        sub,
        "receipt",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "由工作会话（阶段/修复/复盘）提交单元回执（全周期仅允许提交一次）。\n"
            "注意：无独立 `loop review` 子命令；交付（3.x）与修复（3.修-B<k>）的逐轮独立审稿结论须写入回执 frontmatter 的 `reviews` 列表。\n"
            "交付/修复回执的 `delivery_pr` 字段由本命令自动读取已创建的平台 PR 填充，严禁在回执文件中手写 `delivery_pr` 或 `by`。"
        ),
        epilog=(
            "必填字段速查（完整模板见 `loop template receipt`）：\n"
            "  - status: 完成 | 卡住 | 待确认\n"
            "  - checks: status=完成 时必填列表，覆盖简报 done_when 全部条目（每项含 id / ok / evidence）\n"
            "    无业务影响|测试、文档或构建|排除依据|可重复检查。CHANGE-1 等改动逐笔实跑。\n"
            "    简报列出 impact 时填 TE-1,TE-2|影响依据 或 核心|理由、不明|理由、全量|理由。\n"
            "    阶段 4 核实版本并完整填写简报指定基线，逐项填 实跑|基线|命令和结果，可复用项填 复用|指定来源|理由 或 扩验|原因|基线|命令和结果。\n"
            "  - reviews: 交付（3.x）与修复（3.修-B<k>）交完成时必填列表（每项含 round / pass / blocking / summary）\n"
            "  - fixes: 修复批次必填映射 {<pid>: 修好|没修好}；result: 阶段 4 必填 通过|有问题\n\n"
            "交回前离线校验：loop template receipt --validate --brief <简报key> --file <回执.md>"
        ),
    )
    p_rcpt.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_rcpt.add_argument("--file", required=True, help="回执 Markdown 文件路径（YAML frontmatter + 正文）")
    _add_receipt_design_args(p_rcpt)
    p_rcpt.add_argument("--refs")
    p_rcpt.add_argument("--claim")
    p_rcpt.add_argument("--json", action="store_true", help="Output structured JSON")

    p_rul = _add_sub(
        sub,
        "ruling",
        description="由裁决会话提交裁决结论（必填 outcome 与 instructions；模板与校验见 loop template ruling）",
    )
    p_rul.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:裁决:...#<att>")
    p_rul.add_argument("--file", required=True, help="裁决 Markdown 文件路径（YAML frontmatter + 正文）")
    p_rul.add_argument("--refs")
    p_rul.add_argument("--claim")
    p_rul.add_argument("--json", action="store_true", help="Output structured JSON")

    p_clm = _add_sub(
        sub,
        "claim",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="认领或释放单元简报：交付/修复在独立 linked worktree 认领（mode=worktree），非代码单元轻量认领（mode=light）",
        epilog=(
            "常用示例：\n"
            "  - 交付/修复 worktree 认领：loop claim --brief <仓#号>:brief:3.1#1 --json\n"
            "  - 非代码单元轻量认领：loop claim --brief <仓#号>:brief:1#1 --mode light --json\n"
            "  - 多仓附加仓加入：loop claim --brief <简报key> --join <根claim_id> --json\n"
            "  - 已停简报释放认领：loop claim --release --brief <简报key> --json"
        ),
    )
    p_clm.add_argument("--brief", help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_clm.add_argument("--join", help="Active root claim ID for multi-repo secondary worktree join")
    p_clm.add_argument("--resume-claim", dest="resume_claim", help="Existing logged active claim ID to resume index/marker")
    p_clm.add_argument("--release", action="store_true", help="Release local claim marker for a stopped brief")
    p_clm.add_argument("--claim", help="Explicit claim ID (for --release)")
    p_clm.add_argument("--repo", help="Explicit repository slug")
    p_clm.add_argument("--mode", choices=["worktree", "light"], default=None, help="外部跟进仅在简报受管根轻量认领一次，断线用 --resume-claim 和完整认领号")
    p_clm.add_argument("--json", action="store_true")

    # R5-S1: Keep parsers for `problem` and `ask` so calling them produces clean rc=1 ValidationError
    for sub_kind in ("problem", "ask"):
        p_forb = _add_sub(sub, sub_kind)
        p_forb.add_argument("--brief")
        p_forb.add_argument("--file")
        p_forb.add_argument("--refs")

    p_stop = _add_sub(sub, "stop")
    p_stop.add_argument("--action", required=True, help="结束会话动作键。外部跟进按原简报键确认 exited 且后台清空，投递未达须先撤销")
    p_stop.add_argument("--issue")
    p_stop.add_argument("--json", action="store_true", help="Output structured JSON")

    p_pat = _add_sub(
        sub,
        "patrol",
        formatter_class=_PatrolHelpFormatter,
        description="巡检当前活跃需求与会话状态（--dry-run 仅可写 HTTP 传输缓存，不写业务状态与台账；传入外部会话快照时须把全局选项 --host-sessions 写在 patrol 之前）",
        epilog=_patrol_epilog,
    )
    p_pat.add_argument("--prescreen", action="store_true", help="与 --dry-run 同用，维护本机冷却状态，0 唤醒、10 静默、1 降级")
    p_pat.add_argument("--force", action="store_true", help="强制唤醒并更新预筛状态")
    p_pat.add_argument("--issue")
    p_pat.add_argument("--ignore-grace", action="store_true")
    p_pat.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_pat.add_argument("--record-finding", dest="record_finding", choices=["失联", "偏离", "轮数过多"])
    p_pat.add_argument("--target")
    p_pat.add_argument("--obs-id", dest="obs_id")
    p_pat.add_argument("--observed-at", dest="observed_at")
    p_pat.add_argument("--evidence")
    p_pat.add_argument("--json", action="store_true", help="以 JSON 输出巡检结果")

    p_reask = _add_sub(sub, "reask")
    p_reask.add_argument("--ask", required=True, help="Fully-qualified ask key <repo>#<num>:ask:入口:... or ask:合并主分支:...")
    p_reask.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_dg = _add_sub(sub, "ask-downgrade")
    p_dg.add_argument("--issue", required=True)
    p_dg.add_argument("--to", required=True, choices=["直行", "定型", "实证"])
    p_dg.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_void = _add_sub(sub, "void")
    p_void.add_argument("--issue", required=True)
    p_void.add_argument("--comment", required=True, type=int)
    p_void.add_argument("--reason", required=True)
    p_void.add_argument("--json", action="store_true", help="Output structured JSON including wakeup signals")

    p_br = _add_sub(
        sub,
        "brief",
        description="由调度按 loop next 动作落账单元简报（交付/修复单元自动准备 loop/* 基线分支）",
    )
    p_br.add_argument("--action")
    p_br.add_argument("--issue")
    p_br.add_argument("--stage", default="")
    p_br.add_argument("--attempt", type=int, default=1, help="尝试次数。交付或修复重开时第 4 节标明来源和可用证据，重放返回已存正文")
    p_br.add_argument("--session", choices=["阶段", "修复", "裁决", "跟进", "复盘"])
    p_br.add_argument("--key")
    p_br.add_argument("--refs", default="")
    p_br.add_argument("--title")
    p_br.add_argument("--workdir")
    p_br.add_argument("--json", action="store_true", help="跟进按 follow_mode 派发。external 仅原样投递外部宿主，禁止自动回退")

    p_des = _add_sub(
        sub,
        "design",
        description="由搭档更新需求正文并落账新版 design 记录（6 节完整模板见 loop template design，离线校验见 loop design-check）",
    )
    p_des.add_argument("--issue", required=True)
    p_des.add_argument("--file", required=True)
    p_des.add_argument("--origin")
    p_des.add_argument("--stage")
    p_des.add_argument("--refs")
    p_des.add_argument("--max-chars", dest="max_chars", type=int)
    p_des.add_argument("--detail-link", dest="detail_link")
    p_des.add_argument("--companion-out", dest="companion_out")
    p_des.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_mg = _add_sub(
        sub,
        "merge",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="受控原子合并：阶段 PR 合进需求基线（--action，仅调度）、合入测试分支（--to-test）或发布分支（--mainline）",
        epilog=(
            "三种互斥模式示例：\n"
            "  1) 阶段 PR 合进 loop/* 基线（仅调度，动作 key 来自 loop next --json）：\n"
            "     loop merge --action merge:<仓#号>:<单元>#<尝试> [--merge-method merge|squash|rebase] --json\n"
            "  2) 受控合进发布分支（须先落账含 delegate_merge: true 与完整 targets 快照的主干 confirm）：\n"
            "     loop merge --mainline --issue <仓#号> [--repo <owner/repo>] [--pr <PR号或URL>] [--merge-method merge|squash|rebase] --json\n"
            "  3) 需求基线单向合入路线绑定的测试分支（调度/搭档）：\n"
            "     loop merge --to-test --issue <仓#号> [--repo <owner/repo>] --json"
        ),
    )
    p_mg.add_argument("--to-test", action="store_true", help="预合入全部选中仓，再逐仓快进推送测试分支")
    p_mg.add_argument("--action", help="阶段合基线动作 key（来自 loop next --json，仅调度，与 --mainline 互斥）")
    p_mg.add_argument("--mainline", action="store_true", help="执行受控主干合并（搭档/调度，须配合 --issue 且需有效 delegate_merge=true 主干确认）")
    p_mg.add_argument("--update-branch", dest="update_branch", action="store_true", help="主干 PR 仅落后（behind）无冲突时执行受控双亲正向同步，触发 CI 重跑并返回 rc=3（须与 --mainline 同用，与 --action 互斥）")
    p_mg.add_argument("--issue", help="全限定需求号（--mainline 或 --to-test 必填）")
    p_mg.add_argument("--repo", help="目标仓库 slug（--to-test 省略时按路线批量合入）")
    p_mg.add_argument("--pr", help="已有主干 PR/MR 引用（支持正整数裸编号、#n/!n、<repo>#n/<repo>!n 或完整 GitHub PR / GitLab MR URL，按需精确复用或恢复待决合并）")
    p_mg.add_argument("--merge-method", dest="merge_method", choices=["merge", "squash", "rebase"], default=None, help="合并方式（默认遵循仓库配置）")
    p_mg.add_argument("--json", action="store_true")

    p_pr = _add_sub(sub, "pr", description="交付/修复会话受控 PR 管理（仅支持 create）")
    pr_sub = p_pr.add_subparsers(dest="pr_action", required=True, parser_class=_PrCreateParser)
    p_prc = _add_sub(
        pr_sub,
        "create",
        description="由交付（3.x）或修复（3.修-B<k>）会话在推送 loopwork/* 分支后创建或幂等复用指向 loop/* 基线的 PR（交回前执行，供 loop receipt 自动读取 delivery_pr）",
    )
    p_prc.add_argument("--brief", required=True, help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att>")
    p_prc.add_argument("--title", required=True)
    pr_body_grp = p_prc.add_mutually_exclusive_group()
    pr_body_grp.add_argument("--body", help="非空 Markdown 正文，含 Loop: 行最多 256 KiB。与选项同名时用 --body=<正文>")
    pr_body_grp.add_argument(
        "--body-file", help="工作目录内 UTF-8 正文文件，- 表示标准输入。禁止 NUL 和空白正文，含 Loop: 行最多 256 KiB",
    )
    p_prc.add_argument("--claim")
    p_prc.add_argument("--json", action="store_true")

    p_cl = _add_sub(
        sub,
        "close",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="需求收尾与一键关单：支持 --all-steps 单锁串联执行全部收尾步骤，或按 --action 逐步执行（--action 与 --result 互斥）",
        epilog=(
            "常用示例：\n"
            "  - 一键收尾关单（推荐，中断后可原样幂等重跑）：\n"
            '    loop close --issue <仓#号> --result 完成 --reason "主干已合入并验证" --all-steps --json\n'
            "  - 中途暂停或放弃：\n"
            '    loop close --issue <仓#号> --result 暂停 --reason "暂停说明" --all-steps --json\n'
            "  - 调度逐步执行收尾动作：\n"
            "    loop close --action <动作key> [--all-steps] --json"
        ),
    )
    p_cl.add_argument("--action")
    p_cl.add_argument("--issue")
    p_cl.add_argument("--result", choices=["完成", "暂停", "放弃"])
    p_cl.add_argument("--reason")
    p_cl.add_argument("--at-stage")
    p_cl.add_argument("--all-steps", dest="all_steps", action="store_true", help="Single-lock stepwise close execution following Table A4")
    p_cl.add_argument("--json", action="store_true", help="Output structured JSON")

    p_sy = _add_sub(sub, "sync")
    p_sy.add_argument("--issue")
    p_sy.add_argument("--cleanup-obsolete-prs", action="store_true")
    p_sy.add_argument("--adopt-log", dest="adopt_log", action="store_true")
    p_sy.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_st = _add_sub(sub, "status")
    p_st.add_argument("--issue")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--include-ended", action="store_true")

    p_nx = _add_sub(sub, "next")
    p_nx.add_argument("--issue")
    p_nx.add_argument("--json", action="store_true")

    p_gd = _add_sub(
        sub,
        "guard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="命令执行前守门检查与打包 Hook 入口协议说明（支持 CLI 直接校验或 --stdin-json 宿主中立协议）",
        epilog=(
            "打包守门 Hook 脚本（hooks/loop-guard.sh 与 hooks/loop-guard.ps1）获取与挂载：\n"
            "  loop guard --print-hook-paths（stable 为稳定路径，bundled 为随包路径，同步时优先使用稳定副本）\n\n"
            "顶层 cwd 是会话目录，也是相对路径的基准。命令目录可用 Cwd、cwd、workdir 或 working_directory，\n"
            "其中小写 cwd 仅在命令参数内表示命令目录。多个别名解析到不同目录时，守门会拦截该冲突。\n\n"
            "宿主中立 stdin JSON 协议示例（直接通过管道喂给 loop-guard.sh / loop-guard.ps1 或 loop guard --stdin-json）：\n"
            "  1) exit-code 协议（--protocol exit-code；退出码 0 放行且 stdout 洁净，退出码 2 拦截）：\n"
            '     受管目录拦截示例：{"hook_event_name": "PreToolUse", "tool_name": "shell", "cwd": "/path/to/managed/dir", "tool_input": {"command": "git push --force origin main"}}\n'
            '     外仓快路径示例：  {"hook_event_name": "PreToolUse", "tool_name": "shell", "cwd": "/path/to/outside-repo", "workspacePaths": ["/path/to/outside-repo"], "tool_input": {"command": "git status"}}\n'
            "  2) decision-json 协议（--protocol decision-json；退出码 0，stdout 输出单行 {\"decision\":\"allow\"} 或 {\"decision\":\"deny\",\"reason\":\"...\"}）：\n"
            '     受管目录拦截示例：{"hookEventName": "pre_tool_use", "workspacePaths": ["/path/to/managed/dir"], "toolCall": {"name": "shell", "args": {"CommandLine": "git push --force origin main", "Cwd": "/path/to/managed/dir"}}}\n'
            '     外仓零 Python 快路径示例（cwd 与 workspacePaths 均在 Loop 根目录外且无 session_root，薄壳直接放行不启动 Python）：\n'
            '     {"hookEventName": "pre_tool_use", "workspacePaths": ["/path/to/outside-repo"], "toolCall": {"name": "shell", "args": {"CommandLine": "git status", "Cwd": "/path/to/outside-repo"}}}'
        ),
    )
    p_gd.add_argument("--shell", default="auto", choices=["auto", "posix", "powershell", "cmd"])
    p_gd.add_argument("--protocol", dest="protocol", default=None, choices=["auto", "cli", "exit-code", "decision-json"])
    p_gd.add_argument("--session-root", dest="session_root", default=None)
    p_gd.add_argument("--require-session-root", dest="require_session_root", action="store_true")
    p_gd.add_argument("--stdin-json", dest="stdin_json", action="store_true")
    p_gd.add_argument("--print-hook-paths", dest="print_hook_paths", action="store_true")
    p_gd.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    p_gd.add_argument("command", nargs=argparse.REMAINDER)

    p_wh = _add_sub(sub, "where")
    p_wh.add_argument("--issue", required=True)
    p_wh.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_rc = _add_sub(sub, "reconcile")
    p_rc.add_argument("--issue")
    p_rc.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    outbound_help = (
        "外发敏感词在写入前检查。个人 <loop_home>/redact.yaml 与仓库 .xxn-loop/redact.yaml 使用 v: 1。\n"
        ".loop-config.json 的 repos_config.<repo>.outbound_redact 优先于顶层 outbound_redact。\n"
        "  public（默认）检查个人、目标仓及已知本地参与仓的顶层和 public_only 规则。\n"
        "  internal 只检查个人与目标仓的顶层规则。repo_only 只检查目标仓顶层规则。\n"
        "日常输入命中时远端零写入，按字段和行号脱敏后重试。词典损坏时先修复。\n"
        "用 loop config check --json 和 loop doctor --json 核对策略、词典错误与配置漂移。"
    )
    p_doc = _add_sub(sub, "doctor", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=outbound_help)
    p_doc.add_argument("--format", dest="format", choices=["json", "text"], default="json")
    p_doc.add_argument("--json", dest="json_flag", action="store_true")

    p_cfg = _add_sub(
        sub,
        "config",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="查看生效配置（show）、严格校验配置（check）、查看三档路线默认（plan-defaults）或导出标准配置模板（template）",
        epilog=(
            "模板 --scope 三范围用途：\n"
            "  - personal : 导出本机个人偏好 ~/.xxn-loop/preferences.yaml（含 12+1 模型槽位与 concurrency 双层并发上限）\n"
            "  - repo     : 导出仓库工程偏好 <repo>/.xxn-loop/preferences.yaml（优先级高于个人层，不含 models/concurrency）\n"
            "  - json     : 导出基础设施配置 .loop-config.json（含顶层 groups、按仓 owner/local_path 及多轨道 tracks 示例）\n\n"
            ".loop-config.json 核心规则速查：\n"
            "  - groups: 顶层工程组映射 {\"<组名>\": [\"<owner>/<repo>\"]}，配合 status/next/patrol/retro metrics 的 --group 与 --repo 互斥过滤\n"
            "  - repos_config.<owner>/<repo>.owner: 跨平台或跨主机仓库必填（B7），同平台同主机可省略并沿用顶层 owner\n"
            "  - repos_config.<owner>/<repo>.allow_offline: 布尔值，默认 false。为 true 时离线仓列入 offline_skipped_repos，显式查询仍报错\n"
            "  - tracks / default_track: 每条轨道含 base（必填）、test（可选）、release（省略时同 base）及确定默认分支\n"
            "    default_base / default_test / default_release；分支规则支持精确名或单段 * / ? 通配符列表（禁 **、[] 与 loop/、loopwork/）\n\n"
            + outbound_help
        ),
    )
    p_cfg.add_argument("action", choices=["show", "check", "plan-defaults", "template"], help="配置子动作（show | check | plan-defaults | template）")
    p_cfg.add_argument("--repo-dir", dest="repo_dir", help="显式指定目标仓库目录（用于读取工程层偏好或定位配置）")
    p_cfg.add_argument("--scope", choices=["personal", "repo", "json"], default="personal", help="仅用于 template：导出范围（personal | repo | json，默认 personal）")
    p_cfg.add_argument("--json", action="store_true", help="输出结构化 JSON")

    p_init = _add_sub(sub, "init")
    p_init.add_argument("--repo-dir", dest="repo_dir")
    p_init.add_argument("--env-only", dest="env_only", action="store_true")
    p_init.add_argument("--repo")
    p_init.add_argument("--forge", dest="init_forge", choices=["github", "gitlab"])
    p_init.add_argument("--host")
    p_init.add_argument("--owner")
    p_init.add_argument("--mode", choices=["single", "multi"])
    p_init.add_argument("--extra-repo", dest="extra_repo", action="append", default=[])
    p_init.add_argument("--allow-no-ci", dest="allow_no_ci", choices=["yes", "no"])
    p_init.add_argument("--allow-mainline-merge", choices=["yes", "no"],
                        help="是否允许经确认后代合主干（首次省略默认 no，重跑省略保留原值）")
    p_init.add_argument("--merge-method", dest="merge_method", choices=["merge", "squash", "rebase"], default=None)
    p_init.add_argument("--verify-cmd", dest="verify_cmd")
    p_init.add_argument("--confirm", "--yes", dest="confirm", action="store_true")
    p_init.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_init.add_argument("--json", action="store_true")

    p_fol = _add_sub(sub, "follow")
    fol_sub = p_fol.add_subparsers(dest="follow_action", required=True)
    p_fcur = _add_sub(fol_sub, "cursor")
    p_fcur.add_argument("--issue", required=True)
    p_fcur.add_argument("--group", help="跟进群名或别名（非工程组范围过滤）")
    p_fcur.add_argument("--expected-cursor", "--expected-git-cursor", dest="expected_cursor")
    p_fcur.add_argument("--save-poll-cursor", dest="save_poll_cursor")
    p_fcur.add_argument("--claim", help="外部跟进在受管目录传完整 fq_claim_id，含纯拉取。只读查水位免传")
    p_fcur.add_argument("--json", action="store_true")
    reply_scenarios = ("normal", "need-confirm", "defect-triage", "tech-sync")
    p_fchk = _add_sub(fol_sub, "check-reply")
    p_fchk.add_argument("--issue", required=True)
    p_fchk.add_argument("--group", help="跟进群名或别名（非工程组范围过滤）")
    p_fchk.add_argument("--file", required=True)
    p_fchk.add_argument("--scenario", choices=reply_scenarios, default="normal")
    p_fchk.add_argument("--markdown", action="store_true")
    p_fchk.add_argument("--reply-to", dest="reply_to")
    p_fchk.add_argument("--reply-in-thread", dest="reply_in_thread", action="store_true")
    p_fchk.add_argument("--json", action="store_true")
    p_fsnd = _add_sub(fol_sub, "send")
    p_fsnd.add_argument("--issue", required=True)
    p_fsnd.add_argument("--group", required=True, help="跟进群名或别名（非工程组范围过滤）")
    p_fsnd.add_argument("--file", required=True)
    p_fsnd.add_argument("--scenario", choices=reply_scenarios, required=True)
    p_fsnd.add_argument("--expected-sha256", dest="expected_sha256", default=None)
    p_fsnd.add_argument("--idempotency-key", dest="idempotency_key", default=None)
    p_fsnd.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_fsnd.add_argument("--markdown", action="store_true")
    p_fsnd.add_argument("--reply-to", dest="reply_to")
    p_fsnd.add_argument("--reply-in-thread", dest="reply_in_thread", action="store_true")
    p_fsnd.add_argument("--claim", help="外部跟进在受管目录传完整 fq_claim_id，含纯拉取。只读查水位免传")
    p_fsnd.add_argument("--json", action="store_true")
    p_fpol = _add_sub(fol_sub, "poll")
    p_fpol.add_argument("--issue", required=True)
    p_fpol.add_argument("--group", help="跟进群名或别名（非工程组范围过滤）")
    p_fpol.add_argument("--limit", type=int, default=50)
    p_fpol.add_argument("--save-empty-cursor", dest="save_empty_cursor", action="store_true")
    p_fpol.add_argument("--quiet-if-empty", dest="quiet_if_empty", action="store_true")
    p_fpol.add_argument("--claim", help="外部跟进在受管目录传完整 fq_claim_id，含纯拉取。只读查水位免传")
    p_fpol.add_argument("--json", action="store_true")
    p_fmed = _add_sub(fol_sub, "fetch-media")
    p_fmed.add_argument("--issue", required=True)
    p_fmed.add_argument("--group", help="跟进群名或别名（非工程组范围过滤）")
    p_fmed.add_argument("--message-id", dest="message_id", required=True)
    p_fmed.add_argument("--file-key", dest="file_key", required=True)
    p_fmed.add_argument("--type", dest="media_type", choices=["image"], default="image")
    p_fmed.add_argument("--max-bytes", dest="max_bytes", type=int, default=10_485_760)
    p_fmed.add_argument("--claim", help="外部跟进在受管目录传完整 fq_claim_id，含纯拉取。只读查水位免传")
    p_fmed.add_argument("--json", action="store_true")

    p_dc = _add_sub(sub, "design-check")
    p_dc.add_argument("--file", required=True)
    p_dc.add_argument("--repos")
    p_dc.add_argument("--tier", choices=["直行", "定型", "实证"], default="定型")
    p_dc.add_argument("--json", action="store_true")

    p_dv = _add_sub(sub, "design-convert")
    p_dv.add_argument("--file", required=True)
    p_dv.add_argument("--source-link", dest="source_link", required=True)
    p_dv.add_argument("--title")
    p_dv.add_argument("--repo")
    p_dv.add_argument("--repos")
    p_dv.add_argument("--finalized")
    p_dv.add_argument("--out")
    p_dv.add_argument("--max-chars", dest="max_chars", type=int)
    p_dv.add_argument("--detail-link", dest="detail_link")
    p_dv.add_argument("--companion-out", dest="companion_out")
    p_dv.add_argument("--json", action="store_true")

    p_ds = _add_sub(sub, "design-split")
    p_ds.add_argument("--file", required=True)
    p_ds.add_argument("--max-chars", dest="max_chars", type=int, required=True)
    p_ds.add_argument("--detail-link", dest="detail_link", required=True)
    p_ds.add_argument("--out-body", dest="out_body")
    p_ds.add_argument("--out-companion", dest="out_companion")
    p_ds.add_argument("--json", action="store_true")

    p_tpl = _add_sub(sub, "template")
    p_tpl.add_argument("name", choices=["design", "brief", "receipt", "ruling", "bell", "plan", "confirm", "retro", "follow"])
    p_tpl.add_argument("--repo-dir", dest="repo_dir")
    p_tpl.add_argument("--validate", action="store_true")
    p_tpl.add_argument("--file")
    p_tpl.add_argument("--scenario", choices=reply_scenarios, default="normal", help="follow 回复场景，默认 normal")
    p_tpl.add_argument("--title", help="follow 需求名称，省略时从稿件开头的【需求名称】读取")
    p_tpl.add_argument("--markdown", action="store_true", help="按 Markdown 校验 follow 回复中的图片")
    p_tpl.add_argument("--brief", help="Fully-qualified brief key <repo>#<num>:brief:<unit>#<att> for offline validation")
    p_tpl.add_argument("--session")
    p_tpl.add_argument("--unit")
    _add_receipt_design_args(p_tpl)
    p_tpl.add_argument("--json", action="store_true")

    p_hlp = _add_sub(
        sub,
        "help",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="只读向导：聚合环境体检、分层配置、需求状态与随包辅助技能（传入外部会话快照时须把全局选项 --host-sessions 写在 help 之前）",
        epilog=(
            "传入宿主中立会话快照以区分「会话在跑 / 无可信快照 / 退出待巡检 / 新机待接管」四情境：\n"
            "  loop --host-sessions /path/to/host-sessions.json help [--issue <仓#号>] --json\n\n"
            "中性会话快照 JSON 示例（updated_at 须带时区且在 max_age_seconds 有效期内；state 仅取 running 或 exited）：\n"
            '  {"v": 1, "trusted": true, "updated_at": "2026-12-01T10:15:00+08:00", "max_age_seconds": 300, '
            '"sessions": {"owner/repo#1:brief:3.1#1": {"state": "running", "last_activity_at": "2026-12-01T10:15:00+08:00"}}}'
        ),
    )
    p_hlp.add_argument("--issue")
    p_hlp.add_argument("--include-ended", action="store_true")
    p_hlp.add_argument(
        "--topic",
        choices=["auto", "next", "stuck", "config", "partner", "skills", "retro"],
        default="auto",
    )
    p_hlp.add_argument("--question")
    p_hlp.add_argument("--skill")
    p_hlp.add_argument("--skills", action="store_true")
    p_hlp.add_argument(
        "--method",
        help="只读输出指定内置方法论 Markdown（支持 13 份去 .md 名称，只读随包文件）",
    )
    p_hlp.add_argument(
        "--bundle",
        action="store_true",
        help="配合 --method 一次打包输出生效的 common.md、<名称>.md 及仓库 hints.md、本机分仓 hints.local.md 和个人 hints.md（纯 Markdown，缺文件静默跳过）。"
             "intake、planning、delivery、fix 还会在配置非空时附上本机 models.subagent。",
    )
    p_hlp.add_argument("--repo-dir", dest="repo_dir")
    p_hlp.add_argument("--json", action="store_true")

    p_ret = _add_sub(sub, "retro")
    ret_sub = p_ret.add_subparsers(dest="retro_action", required=True)

    p_rmet = _add_sub(
        ret_sub, "metrics",
        description="按首次检出节点统计缺陷，只有主干合入后检出才计线上逃逸。调度窗口与活跃、静默时间分列。"
                    "用 --json 查看有效样本数、总数、缺失原因和已知小计。",
    )
    for command in (p_st, p_nx, p_pat, p_rmet):
        selection = command.add_mutually_exclusive_group()
        selection.add_argument("--repo", dest="scope_repos", action="append", metavar="OWNER/REPO",
                               help="仅处理指定仓库，可重复或用逗号分隔，. 表示当前仓库")
        selection.add_argument("--group", help="仅处理 .loop-config.json 中已登记的工程组")

    p_rmet.add_argument("--issue", action="append", default=[])
    p_rmet.add_argument("--since-issue", action="append", default=[], help="仅盘点指定仓中高于此号的已结束需求")
    p_rmet.add_argument("--since-watermark", action="store_true", help="按仓盘点水位后和低号补结需求")
    p_rmet.add_argument("--all-ended", dest="all_ended", action="store_true")
    p_rmet.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rmet.add_argument("--json", action="store_true")

    p_rval = _add_sub(ret_sub, "validate")
    p_rval.add_argument("--file", required=True)
    p_rval.add_argument("--json", action="store_true")

    p_rred = _add_sub(ret_sub, "redact", description=(
        "复盘出仓合并个人和来源仓 redact.yaml 的顶层与 public_only 规则，不受日常 outbound_redact 限制。"
        "用 loop config check --json 排查词典错误。"
    ))
    p_rred.add_argument("--file", required=True)
    p_rred.add_argument("--issue", action="append", default=[])
    p_rred.add_argument("--redact-config", dest="redact_config", action="append", default=[])
    p_rred.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rred.add_argument("--check", action="store_true")
    p_rred.add_argument("--out")
    p_rred.add_argument("--claim")
    p_rred.add_argument("--json", action="store_true")

    p_rapp = _add_sub(ret_sub, "apply", description=(
        "落地前预检同批批准的个人 redact.yaml 更新。工程项按目标仓 outbound_redact 检查，"
        "Loop 项做含 public_only 的完整出仓复检。"
    ))
    p_rapp.add_argument("--plan", required=True)
    p_rapp.add_argument("--approval", default=None)
    p_rapp.add_argument("--issue", action="append", default=[])
    p_rapp.add_argument("--redact-config", dest="redact_config", action="append", default=[])
    p_rapp.add_argument("--repo-dir", dest="repo_dirs", action="append", default=[])
    p_rapp.add_argument("--loop-repo", dest="loop_repo")
    p_rapp.add_argument("--out-dir", dest="out_dir")
    p_rapp.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_rapp.add_argument("--json", action="store_true")

    p_rnot = _add_sub(
        ret_sub,
        "notes",
        description="盘点、追加、闭环清理并去重重整本机复盘笔记（默认只读预览；--add、--apply 与水位写入仅允许搭档会话或主检出/Loop 外终端落盘）",
    )
    p_rnot.add_argument(
        "--dimension",
        action="append",
        default=[],
        help="添加便签时标记维度，查询时可重复过滤；合法规范值：工程/引擎、流程/方法论、个人/配置（亦支持常用中英文简称，如 工程/引擎/流程/方法论/个人/配置）",
    )
    p_rnot.add_argument("--set-watermark", action="append", default=[], help="经确认后按仓写入复盘水位 <仓#号>")
    p_rnot.add_argument("--pending-issue", action="append", default=[], help="保留仍在途的低号需求 <仓#号>")
    p_rnot.add_argument("--file", default=None, help="显式指定复盘笔记路径（默认 <loop_home>/state/retro-notes.md）")
    p_rnot.add_argument("--add", default=None, help="加锁原子追加一条标准复盘笔记（可选搭配单个 --issue，与 --apply/--resolve-id/--track-id/--wontfix-id 互斥）")
    p_rnot.add_argument("--issue", action="append", default=[], help="按需求号只读过滤或搭配 --add 标定单号（与 --apply 互斥）")
    p_rnot.add_argument("--resolve-id", dest="resolve_id", action="append", default=[], help="将指定笔记 ID 标为已处理并整条移除（可重复）")
    p_rnot.add_argument("--track-id", dest="track_id", action="append", default=[], help="将指定笔记以 <id>=<ref> 标为已转单并整条移除（可重复）")
    p_rnot.add_argument("--wontfix-id", dest="wontfix_id", action="append", default=[], help="将指定笔记 ID 标为不处理并整条移除（可重复）")
    p_rnot.add_argument("--apply", action="store_true", help="加锁原子写回闭环清理与去重重整结果（无变更时幂等跳过）")
    p_rnot.add_argument("--json", action="store_true", help="输出结构化 JSON")

    return p


def _dispatch_offline_cmd(args: argparse.Namespace) -> int | None:
    if args.cmd == "guard":
        from .guard import cmd_guard

        return cmd_guard(args)
    if args.cmd == "desktop" and args.verb == "capabilities":
        from .desktop_catalog import cmd_desktop
        from .installer import build_parser as installer_parser

        return cmd_desktop(args, _main_parser(*_path_defaults()), installer_parser())
    if args.cmd == "doctor":
        from .doctor import cmd_doctor

        return cmd_doctor(args)
    if args.cmd == "config":
        if getattr(args, "action", None) == "template":
            from .config_template import cmd_config_template

            return cmd_config_template(args)
        from .config_layers import cmd_config

        return cmd_config(args)
    if args.cmd == "init":
        from .init_wizard import cmd_init

        return cmd_init(args)
    if args.cmd == "design-check":
        from .commands_template import cmd_design_check

        return cmd_design_check(args)
    if args.cmd == "design-convert":
        from .commands_template import cmd_design_convert

        return cmd_design_convert(args)
    if args.cmd == "design-split":
        from .commands_template import cmd_design_split

        return cmd_design_split(args)
    if args.cmd == "template":
        from .commands_template import cmd_template

        return cmd_template(args)
    if args.cmd == "help":
        from .loop_help import cmd_help

        return cmd_help(args)
    if args.cmd in {"problem", "ask"}:
        from .commands_session import cmd_forbidden_session_cmd

        return cmd_forbidden_session_cmd(args.cmd)
    return None


def _find_guard_subcmd_args(raw_argv: list[str]) -> list[str] | None:
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in {"--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd"}:
            i += 2
            continue
        if any(tok.startswith(f"{f}=") for f in ("--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd")):
            i += 1
            continue
        if tok.startswith("-"):
            return None
        return raw_argv[i + 1 :] if tok == "guard" else None
    return None


_main_parser = lru_cache(maxsize=1)(_build_parser)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    guard_tail = _find_guard_subcmd_args(raw_argv)
    parser = _main_parser(*_path_defaults())
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if guard_tail is not None and exc.code not in (0, None):
            from .guard_hook import emit_guard_fail_closed, extract_guard_protocol_from_argv

            proto = extract_guard_protocol_from_argv(guard_tail)
            return emit_guard_fail_closed(proto, f"loop guard 参数解析失败（exit={exc.code}）")
        raise

    from .repo_dot_loop import repo_config_path

    with repo_config_path(args.config if args._config_explicit else None, fake=args.forge == "fake"):
        return _dispatch(args, guard_tail)


def _dispatch(args: argparse.Namespace, guard_tail: list[str] | None) -> int:
    try:
        offline_rc = _dispatch_offline_cmd(args)
        if offline_rc is not None:
            return offline_rc
    except Exception as exc:
        if args.cmd == "guard":
            from .guard_hook import emit_guard_fail_closed, extract_guard_protocol_from_argv

            proto = extract_guard_protocol_from_argv(guard_tail or [])
            return emit_guard_fail_closed(proto, str(exc))
        if isinstance(exc, (TimeoutError, KeyError, ValueError, OSError)):
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        raise

    from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError
    from .forge_factory import build_cli_runtime
    from .retro_redact import RedactionBlockedError
    from .schema import ValidationError
    from .store import FakeForge
    from .write_log import WriteLogCorruptedError
    from .write_ops import CommitStageError, load_config

    try:
        if args.cmd == "desktop":
            from .desktop_repos import cmd_workspace

            return cmd_workspace(args)
        if args.cmd == "retro":
            from .commands_retro import cmd_retro

            return cmd_retro(args)

        if args.cmd == "patrol" and args.prescreen and not args.dry_run:
            raise ValidationError("--prescreen 须与 --dry-run 配合使用")
        runtime = build_cli_runtime(args, fake_forge_cls=FakeForge, config_loader=load_config)
        config = runtime.config
        if args.host_sessions and args.cmd == "close":
            config = {**config, "host_sessions_path": args.host_sessions}
        forge = runtime.forge
        host_store = runtime.host_store
        write_log = runtime.write_log

        if args.cmd in {"new", "record", "reask", "ask-downgrade", "void", "design", "sync", "status", "next"}:
            from . import commands_partner

            if args.cmd == "new":
                return commands_partner.cmd_new(args, forge, config, write_log=write_log)
            if args.cmd == "record":
                return commands_partner.cmd_record(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "reask":
                return commands_partner.cmd_reask(args, forge, config, write_log=write_log)
            if args.cmd == "ask-downgrade":
                return commands_partner.cmd_ask_downgrade(args, forge, config, write_log=write_log)
            if args.cmd == "void":
                return commands_partner.cmd_void(args, forge, config, write_log=write_log)
            if args.cmd == "design":
                return commands_partner.cmd_design(args, forge, config, write_log=write_log)
            if args.cmd == "sync":
                return commands_partner.cmd_sync(args, forge, config, write_log=write_log)
            if args.cmd == "status":
                return commands_partner.cmd_status(args, forge, config, write_log=write_log, host_store=host_store)
            return commands_partner.cmd_next(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd in {"ruling", "stop", "brief", "close"}:
            from . import commands_session

            if args.cmd == "ruling":
                return commands_session.cmd_ruling(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "stop":
                return commands_session.cmd_stop(args, forge, config, write_log=write_log, host_store=host_store)
            if args.cmd == "brief":
                return commands_session.cmd_brief(args, forge, config, write_log=write_log, host_store=host_store)
            return commands_session.cmd_close(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "patrol":
            from .patrol import cmd_patrol

            return cmd_patrol(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "receipt":
            from .receipt import cmd_receipt

            return cmd_receipt(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "claim":
            from .commands_claim import cmd_claim

            return cmd_claim(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "merge":
            from .commands_merge import cmd_merge

            return cmd_merge(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "pr":
            from .commands_pr import cmd_pr

            return cmd_pr(args, forge, config, write_log=write_log)
        if args.cmd == "where":
            from .tooling import cmd_where

            return cmd_where(args, forge, config, write_log=write_log)
        if args.cmd == "reconcile":
            from .reconcile import cmd_reconcile

            return cmd_reconcile(args, forge, config, write_log=write_log, host_store=host_store)
        if args.cmd == "follow":
            from .action_recheck import fold_issue_for_command
            from .follow import cmd_follow
            from .write_log import file_lock

            return cmd_follow(
                args, forge, config, write_log=write_log, fold_issue_fn=fold_issue_for_command, file_lock_fn=file_lock,
            )
    except CommitStageError as exc:
        payload: dict[str, Any] = {
            "status": "待重试" if exc.exit_code == 3 else "部分提交失败",
            "exit_code": exc.exit_code,
            "stage": exc.stage,
            "issue": exc.issue_ref,
            "error": str(exc),
            "recovery": exc.recovery,
        }
        if exc.landed_comment_ids:
            payload["landed_comment_ids"] = exc.landed_comment_ids
            if len(exc.landed_comment_ids) == 1:
                payload["comment_id"] = exc.landed_comment_ids[0]
        if exc.details:
            payload.update(exc.details)
        payload_json = json.dumps(payload, ensure_ascii=False)
        print(f"ERROR: {exc}", file=sys.stderr)
        print(payload_json, file=sys.stderr)
        print(payload_json)
        return exc.exit_code
    except RedactionBlockedError as exc:
        payload = {
            "ok": False,
            "status": "脱敏阻断",
            "exit_code": 2,
            "error": str(exc),
            "violations": list(exc.violations),
        }
        print(f"ERROR: {exc}", file=sys.stderr)
        print(json.dumps(payload, ensure_ascii=False))
        return 2
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1 if args.cmd == "patrol" and args.prescreen else 3
    except (
        ForgeError,
        ValidationError,
        WriteLogCorruptedError,
        TimeoutError,
        KeyError,
        ValueError,
        OSError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
