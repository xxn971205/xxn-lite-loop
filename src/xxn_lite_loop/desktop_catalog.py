"""Read-only desktop discovery. Examples are data, never dispatched or interpolated."""

import argparse
import json
import re

from . import __version__
from .desktop_fields import field_directory
from .desktop_protocol import AVAILABLE, PREVIEW_VERBS, SCHEMA, VERBS, WRITE_VERB
from .role_table import MAIN_CHECKOUT_COMMAND_ROLE_TABLE as ROLES, MAIN_CHECKOUT_RECORD_ACTION_KINDS
from .schema_core import KIND_SCHEMAS

QUERIES = (
    "doctor --format text", "help --json", "guard --print-hook-paths",
    "config check --repo-dir . --json", "config show --json", "config plan-defaults --json",
    *(f"config template --scope {scope}" for scope in ("personal", "repo", "json")),
    "status --json", "status --include-ended --json", "next --json", "reconcile --json",
    "help --topic stuck --json", "retro metrics --all-ended --json",
    "retro metrics --all-ended --since-watermark --json", "retro notes --json",
    *(f"template {name}" for name in "design plan confirm brief receipt ruling bell retro follow".split()),
    *(f"help --method {name}" for name in (
        "common partner intake planning delivery verification release fix ruling scheduler patrol follow retro"
    ).split()),
    "help --skills --json", "--version",
)

OPERATIONS = {
    "new": "write", "design": "write", "reask": "write", "ask-downgrade": "write",
    "void": "write", "brief": "write", "stop": "write", "claim": "write",
    "pr create": "write", "receipt": "write", "ruling": "write",
    "merge": "merge", "close": "write", "sync": "recover",
    **{f"record {kind}": "write" for kind in (
        "intake plan run ask confirm problem bell patrol follow"
    ).split()},
    "design-check": "read", "design-convert": "file", "design-split": "file", "where": "read",
    "patrol": "cooldown", "follow cursor": "cursor", "follow poll": "cursor",
    "follow check-reply": "read", "follow send": "send", "follow fetch-media": "media",
    "retro notes": "notes", "retro validate": "read", "retro redact": "file", "retro apply": "write",
}

UNIT = "对应简报的工作目录与有效认领"
MAIN = "登记主检出或对应管理角色目录"
CONDITIONS = {
    "init --dry-run --json": ("写入限搭档、主检出或会话外", "目标工程主检出"),
    "claim": ("单元会话认领或加入，释放由调度或搭档处理", "简报工作目录，释放在管理端"),
    "pr create": ("交付或修复", UNIT),
    "receipt": ("阶段、修复或复盘", UNIT),
    "ruling": ("裁决", UNIT),
    "merge": ("调度合入需求基线。调度或搭档可联调，合入主干还需核对当次授权", MAIN),
    "close": ("调度按动作收尾，搭档按结果关闭", MAIN),
    "sync": ("搭档或调度同步，搭档接管写日志，调度清理过期 PR", MAIN),
    "patrol": ("巡检，记录发现须核对角色", "预筛仅限 dry-run，可能维护本机冷却状态"),
    "patrol --dry-run --json": ("巡检预览，不开启预筛", "查询可能更新传输缓存"),
    "record follow": ("搭档管理绑定，调度按动作记录，跟进会话按认领记录", "主检出、角色目录或跟进工作区"),
    "follow cursor": ("查询可读，保存游标限跟进或搭档", "已绑定的需求与群"),
    "follow poll": ("读取增量，保存空页游标限跟进或搭档", "已绑定的需求与群"),
    "follow send": ("跟进或搭档，需发送授权与回复预检", "已绑定的需求与群"),
    "follow fetch-media": ("跟进或搭档", "仅限授权群的图片与受控目录"),
    "retro notes": ("查询可读，写入限搭档、主检出或会话外", "本机便签与水位"),
    "retro redact": ("写出限复盘、搭档或会话外", "复盘会话目录或搭档交接目录，外部终端按实际权限"),
    "retro apply": ("搭档或会话外，需逐项审批", "核对计划及审批目标"),
    "design-convert": ("跟进会话不得指定写出", "指定输出时写本机文件"),
    "design-split": ("跟进会话不得指定写出", "指定输出时写本机文件"),
}
RESTORE = {
    "read": "重新查询", "preview": "核对目标后重新预览", "network": "核对网络后重查",
    "write": "先回读记录。部分写入按返回的恢复指引处理，勿盲目重试",
    "merge": "核对目标提交、平台合并结果与台账，再决定是否补账",
    "recover": "先用 reconcile 对账，再按写日志凭据补账",
    "send": "先核对群消息和发送记录，避免重复发送",
    "cooldown": "核对预筛冷却时间与巡检记录", "cursor": "核对本机游标和群进度",
    "file": "核对输出文件与原稿", "media": "核对本机媒体文件", "notes": "回读便签与水位",
    "install": "核对安装目录及版本，再重新预览", "upgrade": "核对本机版本与升级记录",
}
RETIRED = [
    {"cmd": "loop ask", "routes": ["tools/record-ask"], "reason": "由调度按动作记录提问"},
    {"cmd": "loop problem", "routes": ["tools/record-problem", "tools/receipt"],
     "reason": "由搭档记录问题，或放入阶段 4 验证回执的 problems 列表"},
]


def _conditions(operation: str, effect: str) -> tuple[str, str]:
    if operation.startswith("loop-install "):
        return "本机用户，安装升级须另行确认", "本机安装目录"
    if effect == "read":
        return "只读查询", "按本机可见范围"
    if operation in CONDITIONS:
        return CONDITIONS[operation]
    command, _, variant = operation.partition(" ")
    role = ROLES[command, variant or None]
    if command == "record" and variant in MAIN_CHECKOUT_RECORD_ACTION_KINDS:
        role = "调度按动作记录" if role == "调度" else role + "，调度须按动作记录"
    return role, MAIN


def _children(parser):
    return next((a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {})


def _recipes():
    for query in QUERIES:
        yield "loop " + query, "read", "read"
    for operation, effect in OPERATIONS.items():
        yield f"loop {operation} --help", "help", effect
    yield "loop init --dry-run --json", "preview", "write"
    yield "loop patrol --dry-run --json", "preview", "preview"
    yield "loop-install --check --no-cache", "read", "network"
    yield "loop-install --changelog --offline", "read", "read"
    yield "loop-install --dry-run", "preview", "install"
    yield "loop-install --upgrade --dry-run", "preview", "upgrade"


def _tools(cli, installer):
    for cmd, example, effect in _recipes():
        binary, *args = cmd.split()
        parser = installer if binary == "loop-install" else cli
        for token in args:
            if token not in _children(parser):
                break
            parser = _children(parser)[token]
        slug = cmd.removeprefix("loop ").removesuffix(" --help")
        authorization, directory = _conditions(slug, effect)
        yield {
            "route": "tools/" + re.sub(r"[^a-z0-9._]+", "-", slug).strip("-"),
            "cmd": cmd, "example_effect": example, "operation_effects": [effect],
            "authorization": authorization, "directory": directory, "recovery": RESTORE[effect],
            "help": parser.prog + " --help", "executable": False,
        }


def cmd_desktop(args: argparse.Namespace, cli, installer) -> int:
    if args.verb == WRITE_VERB:
        from .session_context import require_partner_or_outside_session

        require_partner_or_outside_session(action_label="loop desktop config-apply")
    if args.verb != "capabilities":
        raise ValueError(f"desktop {args.verb} 当前不可用，未写入")
    verbs = _children(_children(cli)["desktop"])
    result = {
        "schema": SCHEMA, "engine_version": __version__, "fields": field_directory(),
        "tools": list(_tools(cli, installer)), "retired": RETIRED,
        "protocol": [{
            "verb": verb, "available": verb in AVAILABLE, "help": verbs[verb].prog + " --help",
            "effect": "write" if verb == WRITE_VERB else "preview" if verb in PREVIEW_VERBS else "read",
            "role": ROLES.get(("desktop", verb)),
        } for verb in VERBS],
        "record_kinds": sorted(KIND_SCHEMAS),
        "main_checkout_roles": [{"command": cmd, "variant": variant, "role": role}
                                for (cmd, variant), role in ROLES.items()],
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0
