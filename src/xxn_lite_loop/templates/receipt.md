---
# 状态只能是：完成 / 卡住 / 待确认
# 注意：公共字段 by 及交付/修复的 delivery_pr（{pr, head}）均由 loop receipt 自动填写，严禁手写；
# 交付（3.x）与修复（3.修-B<k>）推干活分支、执行 loop pr create 并完成本地快检与非作者独立实证后即可交回（不等远端 PR CI，由调度合并时守 CI 门禁）；
# 无独立审稿子命令，逐轮非作者独立实证验收（及高危按需深审）结论统一填下方 reviews。
status: 完成
# 完成判定逐条给真实命令或产物证据；status=完成 时全部 ok 必须为 true，且 evidence 不得留空或占位符
checks:
  - id: C1
    ok: false
    evidence: "<请填入真实命令输出或产物链接>"
# 交付小阶段（3.x）与修复批次（3.修-B<k>）随回执一次附带逐轮评审/非作者实证结论（非迟到 status=完成 必填）：
# reviews:
#   - round: 1
#     pass: true
#     blocking: 0
#     summary: "非作者独立实证验收零阻塞通过"
# 阶段 1/2 随回执附带设计正文（或改用 CLI 参数 --design-file）：
# design:
#   origin: "design.md"
#   body: |
#     # 需求设计正文
# 阶段 4 完成时必填 result（通过 / 有问题），有问题时附带 problems 列表：
# result: 通过
# problems:
#   - pid: P1
#     triage: 修
#     state: 待修
#     baseline: rel-1
#     repro: "复现步骤与现象"
# 修复批次（3.修-B<k>）必填 fixes（清单内每个问题逐题标 修好 / 没修好）：
# fixes:
#   P1: 修好
# status=卡住 时填写 reason（卡住 / 争议 / 失败），正文必须写明尝试过什么；
# status=待确认 时填写 question、options（非空列表）、after_confirm（继续 / 完成）。
---

写明本次交付的核心变更、验证命令输出、产物链接或阻塞说明。
关联需求请写 `Loop: <主仓>#<号>`，严禁使用 `Closes/Fixes/Resolves #n`。
