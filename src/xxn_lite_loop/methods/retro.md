# 采集分析复盘方法论（默认）

- 先运行 `loop retro metrics --issue <仓#号> --json`（跨需求汇总可加多个 `--issue` 或 `--all-ended`）获取客观四维事实（① 质量与缺陷、② 返工与打回、③ 耗时与瓶颈、④ 成本与效率）；本机 `<loop_home>/methods/retro.md` 与 `common.md` 个人覆盖优先；宿主未提供的轮数、Token 或费用一律如实标为“未提供”，绝不凭印象估算。
- 阶段 6 运行 `loop retro metrics` 后，若本机存在 `<loop_home>/state/retro-notes.md`，运行只读命令 `loop retro notes --issue <仓#号> --json` 按全限定需求号盘点本需求对应条目合并纳入四路归因（文件不存在则跳过；拟出仓提案仍须经 `loop retro redact` 脱敏复检）。
- 结合 `recall` 与 `reflect` 追查异常指标的第一出错点（结合“先自证再非作者实证验收、交付/修复不等远端 PR CI、调度合基线守 CI”异步交接契约判断耗时与评审轮次），按四路归因：**工程规范与基建**、**个人规范与偏好**、**Loop 本身**、**本次需求偶发因素**（偶发特例明确单列，不叠加长期规则）。
- 严格按结构优先顺序提出纠偏建议：**先工程结构/校验/CI → 再硬配置 → 最后改文档/提示词**；选“文档/提示词”必须写清 `why_not_hardened`。针对「AI 反复漏遵守」项，先评估能否固化为脚本/校验/CI，确不能固化再归 `Loop 本身` 补对应 `methods/*.md`，并附 **1 条脱敏后的触发反例摘要**（`counterexample_summary`），不另建模型侧 Eval 系统。
- 每条建议写清「指标证据 → 根因归属 → 建议改什么 → 落地方式（个人 / 工程 / Loop）」，提交前先跑 `loop retro validate --file <复盘报告.json|.md> --json` 校验四路归因、结构优先与反例摘要字段完整。涉及 Loop 去向的拟出仓草案须传入全部来源需求和对应的本地仓路径，运行 `loop retro redact --file <草案.md> --issue <仓#号> [--issue ...] --repo-dir <本地仓路径> [--repo-dir ...] --check --json`，加载各来源仓的 `.xxn-loop/redact.yaml` 做硬复检。复检 0 命中并提示用户逐字过目后，才能经搭档/终端执行 `loop retro apply`。
- **硬红线**：复盘会话自身绝不私改业务代码、历史台账或任何本机/仓库配置，也禁止执行 `loop retro apply` 与 `loop retro notes --apply`；全部建议经单次回执 `loop receipt` 交回供用户确认后由搭档或终端落地清理。
