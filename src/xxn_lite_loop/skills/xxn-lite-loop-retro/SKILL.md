---
name: xxn-lite-loop-retro
description: 独立复盘一批已结束需求，先只读汇报，等待用户逐项确认。
---

# 独立复盘

跨单复盘须按 `preferences.yaml` 的 `models.retro` 新开独立顶层复盘会话，禁止搭档在当前窗口派子任务代跑。第一步只读盘点，汇报后停步等待用户逐项确认。

## 第一步 只读盘点

开工先运行 `loop help --method retro --bundle` 加载生效的 `common.md`、`retro.md` 和已有的 `hints.md`。先用 `reframe` 重述问题，用 `sharpen` 收敛假设，用 `benchmark-checklist` 审查混淆变量。再运行 `loop retro metrics --all-ended --since-watermark --json` 与 `loop retro notes --json`。指定起点时用 `--since-issue <仓#号>` 替代水位过滤，单个需求复盘用 `loop retro metrics --issue <仓#号> --json`。

- 逐仓列出水位区间、实际单号和建议水位。说明 pending_issues 中哪些低号还在途，哪些本轮补入。没有新结单时如实报告。
- 按质量与缺陷、返工与驳回、耗时与瓶颈、成本与效率列四维客观指标。成本按有效交付、审稿返工、控制面三分账列出。四段耗时分别列有效施工、审稿返工、控制面调度、外部 CI 与人工等待，区分调度活跃与静默空窗，注明样本量、分母和未提供项。对照审稿遏制信号与逃逸缺陷，避免把少审直接视为提效。
- 将摩擦按工程/引擎、流程/方法论、个人/配置归因。每项给出可复查的单号或便签、影响、建议处置和验证方法，分清事实与推断。

汇报前，将结构化复盘草案写到系统临时目录，运行 `loop retro validate --file <临时草案.json|.md> --json` 自检。修正并通过校验后再汇报，清理临时文件。

**到此停步，等待用户逐项确认。** 盘点回合零工作区和配置修改、零笔记或水位写入、零建单，不把建议当授权。

## 第二步 按批准项执行

仅在用户明确拍板后，逐项按授权落地改动或建单。要闭环笔记时先预览指定编号，再用同一组参数加 `--apply`。仅在用户批准推进水位后，按仓用 `loop retro notes --set-watermark <仓#号>` 写入已盘点上限，逐个附上 `--pending-issue <仓#号>` 保留在途低号。回读增量结果，说明已执行和保留项。
