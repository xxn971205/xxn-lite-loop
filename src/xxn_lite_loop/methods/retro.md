# 采集分析复盘方法论

## Loop 硬协议与冲突红线（不可覆盖）

执行 **5 步科学闭环**。轮数、Token、费用或活跃区间缺失标「未提供」，禁止估算。

1. **问题重框与收敛（`problem_framing`）**。用 `reframe` 重述瓶颈（`essential_problem`），用 `sharpen` 列假设（`hypotheses`）。
   用 `benchmark-checklist` 核对口径，列明剔除的混淆变量（`excluded_confounders`），如复杂度、并发、网络波动。
2. **基线对照与分账采集（`baseline_comparison`）**。用 `loop retro metrics --issue <仓#号> --json` 查四维指标。列有效数/总数、缺失原因与已知小计。
   三分账成本看有效交付、审稿返工、控制面。四段耗时看有效施工、审稿返工、控制面调度、外部 CI 与人工等待。调度窗口、活跃与静默空窗分列。
   多单重复 `--issue`。批量用 `loop retro metrics --all-ended --since-watermark --json`，水位可换 `--since-issue <仓#号>`。`--repo` 与 `--group` 互斥。
   用 `loop retro notes --issue <仓#号> --json` 查 `<loop_home>/state/retro-notes.md`。注明对照类型（离线固定集 A/B、同档位前后对照、首次建基线）、基线锚点和分账差异。
3. **第一出错点追因与四路归因**。按异步交接契约核对耗时和轮次。区分工程规范与基建、个人规范与偏好、Loop 本身、本次需求偶发因素。偶发单列，不加长期规则。
4. **结构优先硬化与审稿遏制双边校准（`review_containment_balance`）**。按需求基线合入后、合入主干前、合入主干后、未知分列。仅主干后算线上逃逸，无 PID 冲突单列。
   对照遏制不足和过度遏制，选保持、收紧或放松。先工程结构/校验/CI，再硬配置，最后文档/提示词（必填 `why_not_hardened`）。
   AI 反复漏遵守且无法硬化时归 Loop 本身，补 `methods/*.md` 和脱敏 `counterexample_summary`。
5. **下一轮对照试验判据（`next_experiment`）**。写指标（`metric`）、基线锚点（`baseline_anchor`）、成功（`success_criteria`）和回退判据（`rollback_criteria`），供下次第 2 步对照。

- **提交前强校验与脱敏**。逐条写指标证据、根因、改法、落地方式（个人 / 工程 / Loop）。必跑 `loop retro validate --file <复盘报告.json|.md> --json` 校验科学复盘四段、枚举、归因与结构优先。
  出仓合并个人与来源仓 `redact.yaml` 顶层及 `public_only`，不因日常 `outbound_redact` 放宽。用 `loop config check --json` 查词典，命中先脱敏再复查。
  出仓至 Loop 须带全部来源需求和本地仓路径，跑
  `loop retro redact --file <草案.md> --issue <仓#号> [--issue ...] --repo-dir <本地仓路径> [--repo-dir ...] --check --json`。
  0 命中且用户逐字过目后，方由搭档或终端执行 `loop retro apply --plan <计划> --approval <批准文件>`。
- 阶段复盘不改业务代码、历史台账或配置，禁执行 `loop retro apply` 与 `loop retro notes --apply`。一次 `loop receipt` 交回全部建议，用户确认后由搭档或终端清理。
- 独立跨单盘点用 `xxn-lite-loop-retro`，先只读汇报，用户逐项确认后执行批准项。
- 桌面盘点见 common.md。按计划、摘要、条目核验，转单不算验证。

## 默认内环实践（零配置开箱基线）

- 用 `recall` 还原台账时间线，用 `reflect` 区分重复原因与偶发事件。
