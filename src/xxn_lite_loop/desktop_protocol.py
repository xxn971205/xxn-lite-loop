"""The public desktop.v1 namespace. Availability is separate from classification."""

SCHEMA = "desktop.v1"
READ_VERBS = ("capabilities", "repos", "observe", "issue-read", "config-read",
              "retro-inventory", "retro-reports", "retro-report")
PREVIEW_VERBS = ("init-preview", "config-preview", "verification-preview")
WRITE_VERB = "config-apply"
VERBS = (*READ_VERBS, *PREVIEW_VERBS, WRITE_VERB)


AVAILABLE = {
    "capabilities": "只读列出引擎版本、字段、工具示例、实际后果与角色限制。目录不授予执行权限。",
    "repos": "一次查询全部登记工程的绑定、就绪、覆盖与需求状态。默认不含已结束。",
    "observe": "同轮查询工程、台账未停、宿主观测、名额、排队和巡检信号。不刷新宿主，不执行巡检。",
    "verification-preview": "只读核对逐项实测来源、当前基线和改动检查。加 --plan-stdin 试算候选计划，不提交或授权。",
    "issue-read": "按主仓和单号只读正文、有效提问与证据。仅返回摘要匹配的设计。",
    "retro-inventory": "只读查询各仓历史、水位、低号补结与未观测保留项。缺口不建议推进。",
    "retro-reports": "列出本机 state 内与登记仓关联的复盘报告。加 --include-content 读取报告、改进凭据和摩擦原文，仅供本人查阅。",
    "retro-report": "按 retro-reports 返回的 plan_sha256 读取本机单份报告与改进凭据，不接收路径。",
    "config-read": "本机读取全部登记工程的偏好来源、路线默认值、模型候选与提示原文。输出仅供本人查阅。",
    "config-preview": ('从标准输入读取 JSON，如 {"edits":[{"layer":"personal","key":"review_limit","op":"set","value":4}]}。'
                       '工程层用 layer=repo 并指定 repo，可附 plan 显式路线字段。登记用 layer=registration 和 repo 单仓单独试算，不带 plan。remove 不带 value。仅本机试算，不写文件。无 plan 时返回用于确认保存的 preview_id。'),
    WRITE_VERB: ('仅搭档、登记主检出或独立终端可保存偏好或单仓本机登记。标准输入传入 config-preview 的原 edits 与 preview_id，'
                 '如 {"edits":[{"layer":"personal","key":"review_limit","op":"set","value":4}],"preview_id":"…"}。'
                 '冲突先刷新，部分写入用 config-read 核实后只重算未完成项。登记仅支持 allow_offline、allow_no_ci、allow_mainline_merge 和 default_track，不改变单次授权，不执行合并。'),
    "init-preview": "仅预览所选主检出的接入缺项和体检结果。不登记、不写文件。",
}


def register_commands(sub):
    desktop = sub.add_parser("desktop", help="桌面能力目录与协议诊断", allow_abbrev=False,
                             description="开放 capabilities、repos、observe、issue-read、verification-preview、config-read、config-preview、config-apply、init-preview、retro-inventory、retro-reports 和 retro-report。")
    verbs = desktop.add_subparsers(dest="verb", required=True)
    for verb in VERBS:
        summary = AVAILABLE.get(verb, "保留协议，当前不可用。")
        parser = verbs.add_parser(verb, help=summary, description=summary, allow_abbrev=False)
        parser.add_argument("--schema", required=True, choices=[SCHEMA], help="指定桌面协议版本")
        parser.add_argument("--json", required=True, action="store_true", help="输出结构化结果")
        if verb in {"repos", "observe", "issue-read", "verification-preview"}:
            parser.add_argument("--include-ended", action="store_true", help="同时查询已结束需求")
        if verb in {"issue-read", "verification-preview"}:
            parser.add_argument("--issue", required=True, help="登记的主仓#单号")
            if verb == "issue-read":
                parser.add_argument("--version", type=int, help="指定设计版本号，默认当前版")
            else:
                parser.add_argument("--plan-stdin", action="store_true", help="从标准输入读取计划 Markdown 前置字段或 JSON，引用放 refs")
            parser.add_argument("--identity", help="限定为先前工程查询返回的身份摘要")
        if verb == "retro-inventory":
            parser.set_defaults(include_ended=True)
        if verb in {"retro-reports", "retro-report"}:
            parser.add_argument("--identity", help="限定为先前工程查询返回的身份摘要")
        if verb == "retro-reports":
            parser.add_argument("--include-content", action="store_true", help="包含本机敏感正文与便签，勿外发")
        if verb == "retro-report":
            parser.add_argument("--plan-sha256", required=True, help="索引中的完整计划摘要")
        if verb == "init-preview":
            parser.add_argument("--repo-dir", required=True, help="选定的本地主检出目录")
