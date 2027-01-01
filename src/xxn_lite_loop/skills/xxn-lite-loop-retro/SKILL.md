---
name: xxn-lite-loop-retro
description: 独立复盘一批已结束需求，先只读汇报，等待用户逐项确认。
---

# 独立复盘

跨单复盘须按 `preferences.yaml` 的 `models.retro` 新开独立顶层复盘会话，禁止搭档在当前窗口派子任务代跑。第一步只读盘点，汇报后停步等待用户逐项确认。

## 第一步 只读盘点

开工先运行 `loop help --method retro --bundle` 加载生效的 `common.md`、`retro.md` 和已有的团队、本机分仓与个人提示词。先确定范围，再写报告。

桌面复盘能力可用 `loop desktop capabilities --schema desktop.v1 --json` 核对。查阅工具说明不推进水位。复盘协议不可用时，按下列命令盘点。

用 `loop desktop repos --include-ended --schema desktop.v1 --json` 核对已结束需求及各仓覆盖。未查全不能判定无历史。接入缺项仅在用户选定的主检出运行 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json` 预览。

用 `loop desktop observe --schema desktop.v1 --json` 核对当前占用和巡检信号。历史需求可加 `--include-ended`。当前角色配置不能证明历史会话实际调用了哪个模型。

回看已结束单时用 `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json --include-ended`，在 `timeline` 查验收证据。可加 `--version 1` 核对设计版本，不用未匹配的正文推断历史设计。用 `loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json --include-ended` 追溯复用来源和改动检查，缺证单列。

运行 `loop desktop retro-inventory --schema desktop.v1 --json` 对照候选和 `unobserved_pending`。缺口不可当零。运行 `loop desktop retro-reports --schema desktop.v1 --json` 查本机索引，再用 `loop desktop retro-report --plan-sha256 <摘要> --schema desktop.v1 --json` 核对建议。只认同一计划、摘要和条目的凭据。审批、转单、成包和交付均不证明验证通过。

用 `loop desktop config-read --schema desktop.v1 --json` 只核对当前偏好和登记策略。登记开关不能证明当时有合并授权。历史路线以当时的需求记录为准，不能从当前候选反推实际调用。个人偏好与提示原文留在本机。`loop desktop config-preview --schema desktop.v1 --json` 从标准输入读取草稿，只能试算后续影响，不能当作历史执行证据。复盘会话禁止执行 `loop desktop config-apply --schema desktop.v1 --json`。需保存的偏好与单仓登记交搭档分开试算和确认。

- 运行 `loop retro metrics --all-ended --since-watermark --json`。按组加 `--group <组名>`，按仓加 `--repo <仓>`，两者互斥。单需求动作去掉 `--group`，`follow` 的 `--group` 指跟进群名或别名。指定起点用 `loop retro metrics --all-ended --since-issue <仓#号> --json`，只取该仓高于指定号码的已结束需求。指定单据用 `loop retro metrics --issue <仓#号> --json`，可重复 `--issue`。
- 逐仓列出水位区间、实际单号和建议水位。说明 `pending_issues` 中哪些低号仍在途、哪些已结单并补入本轮。没有新结单时如实报告。
- `loop retro notes --json` 只读盘点，可重复 `--dimension` 过滤。随手便签三维度为 `工程/引擎`、`流程/方法论`、`个人/配置`。日常由搭档或终端用 `loop retro notes --add "<环节与现象>" --dimension 工程/引擎 --issue <仓#号>` 追加，每条最多一个维度和一个需求。盘点时不追加。

按 `loop template retro` 写 5 步科学复盘，分清事实与推断。

1. `problem_framing`。用 `reframe` 重述核心问题，`sharpen` 收敛假设，`benchmark-checklist` 排除复杂度、并发、网络等混淆因素。
2. `baseline_comparison`。写清基线锚点与对照方式。按质量与缺陷、返工与驳回、耗时与瓶颈、成本与效率列四维指标。成本三分账为有效交付、审稿返工、控制面。四段耗时为有效施工、审稿返工、控制面调度、外部 CI 与人工等待。区分调度活跃与静默空窗，注明样本量和分母，缺数据标「未提供」。按 `telemetry_coverage` 列缺失原因与已知小计。缺 `active_spans` 时调度窗口不能充当活跃时间。CI 首过率旁列有证据单元数与全部单元数。
3. 追到第一出错点。正式报告四路归因为 **工程规范与基建**、**个人规范与偏好**、**Loop 本身**、**本次需求偶发因素**。每项附可复查单号或便签、影响、处置建议和验证方法。偶发因素单列，不加长期规则。
4. `review_containment_balance`。对照审稿遏制与逃逸缺陷，判断保持、收紧或放松。少审不能单独证明提效。按 `detection_stage_counts` 区分基线后、主干前、主干后和未知。仅主干后计线上逃逸，无 PID 主干冲突单列。优先工程结构、校验与 CI，其次配置。选文档或提示词时必填 `why_not_hardened`。
5. `next_experiment`。说明指标、基线锚点、成功与回退判据。

汇报前，将结构化复盘草案写到系统临时目录，运行 `loop retro validate --file <临时草案.json|.md> --json` 自检。修正并通过校验后再汇报，清理临时文件。

拟出仓草案须运行 `loop retro redact --check --file <草案.md> --issue <仓#号> --repo-dir <本地仓路径> --json`。重复传入全部来源需求与本地仓路径。传入独立工作树时，脱敏检查对工作树和主检出的 `.xxn-loop/redact.yaml` 取并集。任一侧损坏或链接悬空都会阻止出仓。命中时先修订再复查，零命中后仍须用户逐字过目。

复盘出仓合并个人 `<loop_home>/redact.yaml` 与全部来源仓词典的顶层和 `public_only` 规则。即使日常 `outbound_redact` 为 `internal` 或 `repo_only` 也要检查两层。用 `loop config check --json` 查词典错误，`loop doctor --json` 查配置漂移。报告不引用原词、正则或未脱敏片段。

**到此停步，等待用户逐项确认。** 盘点回合零工作区和配置修改、零笔记或水位写入、零建单，不把建议当授权。

## 第二步 按批准项执行

用户逐项批准后，由搭档或终端按权限执行。阶段复盘只交回执，不自行落地。

- 同批批准的个人词典更新在写入前就参与检查。工程项按目标仓策略命中返回 `rc=1`，Loop 项出仓复检命中返回 `rc=2`。脱敏后重新预览。
- 落地计划先用 `loop retro apply --plan <计划> --dry-run --json` 核对审批模板，再用 `loop retro apply --plan <计划> --approval <审批单.json> --json` 执行获批项。
- 闭环笔记先用 `loop retro notes --resolve-id <编号>` 预览。转单用 `--track-id <编号>=<引用>`，不处理用 `--wontfix-id <编号>`。核对后按原选择加 `--apply`，不混用 `--issue`。
- 仅在用户批准推进水位后，按仓用 `loop retro notes --set-watermark <仓#号>` 写入已盘点上限，逐个附上 `--pending-issue <仓#号>` 保留在途低号。与便签操作分开执行。回读增量结果，说明已执行和保留项。
