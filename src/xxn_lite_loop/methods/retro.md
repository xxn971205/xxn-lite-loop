# 采集分析复盘方法论

## Loop 硬协议与冲突红线（不可覆盖）

执行 **5 步科学闭环**。轮数、Token、费用或活跃区间缺失标「未提供」，禁止估算。

1. **问题重框与收敛（`problem_framing`）**：先用 `reframe` 重述本质瓶颈（`essential_problem`），用 `sharpen` 列出待检验假设（`hypotheses`），
   用 `benchmark-checklist` 核对测量口径并显式剔除混淆变量（`excluded_confounders`，如需求复杂度差异、并发窗口或偶发网络波动）。
2. **基线对照与分账采集（`baseline_comparison`）**：运行 `loop retro metrics --issue <仓#号> --json`采集客观四维事实、
   三分账成本（有效交付 / 审稿返工 / 控制面）与四段耗时（有效施工 / 审稿返工 / 控制面调度活跃 vs 静默空窗 / 外部 CI 与人工等待）；
   指定多单重复 `--issue`。批量用 `loop retro metrics --all-ended --since-watermark --json`，或把水位参数换成 `--since-issue <仓#号>`。按仓 `--repo` 与按组 `--group` 互斥。
   本机 `<loop_home>/state/retro-notes.md` 用 `loop retro notes --issue <仓#号> --json` 盘点。注明对照类型（`离线固定集 A/B` / `同档位前后对照` / `首次建基线`）、基线锚点与分账对比。
3. **第一出错点追因与四路归因**：结合异步交接契约核对耗时与轮次，追查第一出错点：**工程规范与基建**、**个人规范与偏好**、**Loop 本身**、**本次需求偶发因素**（偶发单列，不叠加长期规则）。
4. **结构优先硬化与审稿遏制双边校准（`review_containment_balance`）**：按 **先工程结构/校验/CI → 再硬配置 → 最后改文档/提示词** 提出纠偏建议（选文档/提示词必写 `why_not_hardened`；
   「AI 反复漏遵守」优先硬化，确不能固化再归 `Loop 本身` 补 `methods/*.md` 并附脱敏 `counterexample_summary`）。对照遏制不足与过度遏制指标校准（`保持` / `收紧` / `放松`）。
5. **下一轮对照试验判据（`next_experiment`）**：写明下一轮验证指标（`metric`）、基线锚点（`baseline_anchor`）、成功判据（`success_criteria`）与回退判据（`rollback_criteria`），自动衔接下次复盘第 2 步。

- **提交前强校验与脱敏**：每条建议写清「指标证据 → 根因归属 → 建议改什么 → 落地方式（个人 / 工程 / Loop）」，提交前必跑 `loop retro validate --file <复盘报告.json|.md> --json` 校验 4 大科学复盘段、合法枚举、四路归因与结构优先。
  出仓合并个人与来源仓 `redact.yaml` 顶层及 `public_only`，不因日常 `outbound_redact` 放宽。用 `loop config check --json` 查词典，命中先脱敏再复查。
  拟出仓至 Loop 的草案须传入全部来源需求与本地仓路径，
  跑 `loop retro redact --file <草案.md> --issue <仓#号> [--issue ...] --repo-dir <本地仓路径> [--repo-dir ...] --check --json`（0 命中并经用户逐字过目后，
  方由搭档或终端执行 `loop retro apply --plan <计划> --approval <批准文件>`）。
- 阶段复盘不改业务代码、历史台账或配置，禁执行 `loop retro apply` 与 `loop retro notes --apply`。全部建议用一次 `loop receipt` 交回，用户确认后由搭档或终端落地清理。
- 独立跨单盘点用 `xxn-lite-loop-retro`，先只读汇报，等待用户逐项确认后再执行批准项。
- 桌面盘点见 common.md。按计划、摘要、条目核验，转单不算验证。

## 默认内环实践（零配置开箱基线）

- 用 `recall` 从台账还原时间线，再用 `reflect` 对照多次失败，区分可重复的原因和偶发事件。
