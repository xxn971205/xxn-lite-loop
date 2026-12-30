# 5 步科学复盘报告模板

## 1. 问题重框与收敛（`problem_framing`）
- **本质瓶颈**：首轮交付漏检契约字段同步导致额外评审返工与等待耗时上升。
- **待检验假设**：将跨模块契约一致性校验固化进本地单测与 CI 后，R1 契约类阻塞项归零。
- **剔除混淆变量**：剔除跨仓库首次冷装耗时差异与人工隔夜审批等待窗口。

## 2. 基线对照与分账采集（`baseline_comparison`）
- **对照类型**：`首次建基线`（可选：`离线固定集 A/B` / `同档位前后对照` / `首次建基线`）
- **基线锚点**：`owner/repo#1 (定型档位首单基线)`
- **四段耗时与三分账成本对比**：有效施工 1800s / 审稿返工 600s / 控制面调度窗口 4800s（活跃与静默空窗均未提供，缺活跃区间） / 外部 CI 与人工等待 900s；费用样本 0/3，缺快照，三分账成本和已知小计均为「未提供」。

## 3. 第一出错点追因与四路归因
- 区分工程规范与基建 / 个人规范与偏好 / Loop 本身 / 本次需求偶发因素（偶发单列不叠规则）。

## 4. 结构优先硬化与审稿遏制双边校准（`review_containment_balance`）
- **遏制不足信号**：R2+/返工阻塞 0 轮，裁决率 0.0，经裁决/确认驳回放行占比 未提供。
- **过度遏制信号**：需求基线合入后、合入主干前、合入主干后、未知节点各 0 项，无 PID 主干冲突 0 次，`normal_entry_contract_miss` 捕获 0 项。
- **校准结论**：`保持`（可选：`保持` / `收紧` / `放松`）

## 5. 下一轮对照试验判据（`next_experiment`）
- **验证指标**：审稿返工耗时占比与 R1 契约类阻塞项数
- **基线锚点**：`owner/repo#1`
- **成功判据**：下 2 个同档位需求 R1 契约类阻塞项降为 0 且审稿返工占比下降 >= 30%
- **回退判据**：若阶段 4 或合入后新检出契约漏网问题 >= 1 项，则回退简化项并加强契约单测覆盖

<!-- retro:v1
{
  "v": 1,
  "plan_id": "retro-plan-example-1",
  "source_issues": [
    "owner/repo#1"
  ],
  "problem_framing": {
    "essential_problem": "首轮交付漏检契约字段同步导致额外评审返工与等待耗时上升。",
    "hypotheses": [
      "将跨模块契约一致性校验固化进本地单测与 CI 后，R1 契约类阻塞项归零"
    ],
    "excluded_confounders": [
      "剔除跨仓库首次冷装耗时差异与人工隔夜审批等待窗口"
    ]
  },
  "baseline_comparison": {
    "comparison_type": "首次建基线",
    "baseline_anchor": "owner/repo#1 (定型档位首单基线)",
    "breakdown_comparison": {
      "duration_breakdown": "有效施工 1800s / 审稿返工 600s / 控制面调度窗口 4800s（活跃与静默空窗均未提供，缺活跃区间） / 外部 CI 与人工等待 900s",
      "cost_breakdown": "有效交付 未提供 / 审稿返工 未提供 / 控制面 未提供（费用样本 0/3，缺快照，已知小计未提供）"
    }
  },
  "review_containment_balance": {
    "under_containment_signals": "R2+/返工阻塞 0 轮，裁决率 0.0，经裁决/确认驳回放行占比 未提供",
    "over_containment_signals": "需求基线合入后、合入主干前、合入主干后、未知节点各 0 项，无 PID 主干冲突 0 次，normal_entry_contract_miss 捕获 0 项",
    "calibration": "保持"
  },
  "next_experiment": {
    "metric": "审稿返工耗时占比与 R1 契约类阻塞项数",
    "baseline_anchor": "owner/repo#1（R1 阻塞 1 项，审稿返工 600s）",
    "success_criteria": "下 2 个同档位需求 R1 契约类阻塞项降为 0 且审稿返工占比下降 >= 30%",
    "rollback_criteria": "若阶段 4 或合入后新检出契约漏网问题 >= 1 项，则回退简化项并加强契约单测覆盖"
  },
  "items": [
    {
      "id": "R1",
      "metric_evidence": [
        "owner/repo#1 阶段 3.1 评审第 1 轮出现 1 个契约字段遗漏阻塞项，总返工 1 轮"
      ],
      "root_cause_category": "工程规范与基建",
      "fix_layer": "工程结构/校验/CI",
      "destination": "工程",
      "delivery_mode": "issue",
      "proposal": "在仓库单测中补充契约字段一致性静态校验，避免人工遗漏同步更新。",
      "target": {
        "forge_kind": "github",
        "host": "github.com",
        "repo": "owner/repo"
      },
      "title": "补充契约字段一致性静态校验",
      "body": "基于复盘事实，将跨模块契约同步检查固化为单测与 CI 门禁。"
    }
  ],
  "repeated_noncompliance": []
}
-->
