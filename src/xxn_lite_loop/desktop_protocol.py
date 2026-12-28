"""The public desktop.v1 namespace. Availability is separate from classification."""

SCHEMA = "desktop.v1"
READ_VERBS = ("capabilities", "repos", "observe", "issue-read", "config-read",
              "retro-inventory", "retro-reports", "retro-report")
PREVIEW_VERBS = ("init-preview", "config-preview")
WRITE_VERB = "config-apply"
VERBS = (*READ_VERBS, *PREVIEW_VERBS, WRITE_VERB)


def register_commands(sub):
    desktop = sub.add_parser("desktop", help="桌面能力目录与协议诊断", allow_abbrev=False,
                             description="仅开放 capabilities。其余协议保留，调用不会写入。")
    verbs = desktop.add_subparsers(dest="verb", required=True)
    for verb in VERBS:
        summary = ("只读列出引擎版本、字段、工具示例、实际后果与角色限制。目录不授予执行权限。"
                   if verb == "capabilities" else "保留协议，当前不可用。")
        parser = verbs.add_parser(verb, help=summary, description=summary, allow_abbrev=False)
        parser.add_argument("--schema", required=True, choices=[SCHEMA], help="指定桌面协议版本")
        parser.add_argument("--json", required=True, action="store_true", help="输出结构化目录")
