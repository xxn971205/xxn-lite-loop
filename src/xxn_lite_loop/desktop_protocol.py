"""The public desktop.v1 namespace. Availability is separate from classification."""

SCHEMA = "desktop.v1"
READ_VERBS = ("capabilities", "repos", "observe", "issue-read", "config-read",
              "retro-inventory", "retro-reports", "retro-report")
PREVIEW_VERBS = ("init-preview", "config-preview")
WRITE_VERB = "config-apply"
VERBS = (*READ_VERBS, *PREVIEW_VERBS, WRITE_VERB)


AVAILABLE = {
    "capabilities": "只读列出引擎版本、字段、工具示例、实际后果与角色限制。目录不授予执行权限。",
    "repos": "一次查询全部登记工程的绑定、就绪、覆盖与需求状态。默认不含已结束。",
    "observe": "同轮查询工程、台账未停、宿主观测、名额、排队和巡检信号。不刷新宿主，不执行巡检。",
    "init-preview": "仅预览所选主检出的接入缺项和体检结果。不登记、不写文件。",
}


def register_commands(sub):
    desktop = sub.add_parser("desktop", help="桌面能力目录与协议诊断", allow_abbrev=False,
                             description="开放 capabilities、repos、observe 和 init-preview。其余协议保留。")
    verbs = desktop.add_subparsers(dest="verb", required=True)
    for verb in VERBS:
        summary = AVAILABLE.get(verb, "保留协议，当前不可用。")
        parser = verbs.add_parser(verb, help=summary, description=summary, allow_abbrev=False)
        parser.add_argument("--schema", required=True, choices=[SCHEMA], help="指定桌面协议版本")
        parser.add_argument("--json", required=True, action="store_true", help="输出结构化结果")
        if verb in {"repos", "observe"}:
            parser.add_argument("--include-ended", action="store_true", help="同时查询已结束需求")
        if verb == "init-preview":
            parser.add_argument("--repo-dir", required=True, help="选定的本地主检出目录")
