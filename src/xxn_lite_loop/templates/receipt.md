---
# 状态只能是：完成 / 卡住 / 待确认
# 注意：公共字段 by 及交付/修复的 delivery_pr（{pr, head}）均由 loop receipt 自动填写，严禁手写；
# 交付（3.x）与修复（3.修-B<k>）推干活分支、执行 loop pr create 并完成本地快检与非作者独立实证后即可交回（不等远端 PR CI，由调度合并时守 CI 门禁）；
# 无独立审稿子命令，逐轮非作者独立实证验收（及高危按需深审）结论统一填下方 reviews。
status: 完成
# checks 的 id 与简报完成判定逐项对应（默认 C1..Ck），不可为空、重复、缺项或多填。
# 完成或待确认后完成须覆盖全部判定，evidence 写真实命令或产物证据，不得留空或使用占位符。
# 仅阶段 4 报 result: 有问题 且存在未结问题时允许 ok: false，其余完成态要求全部 ok: true。
checks:
  - id: C1
    ok: false
    evidence: "<请填入真实命令输出或产物链接>"
# 交付小阶段（3.x）与修复批次（3.修-B<k>）随回执一次附带逐轮评审/非作者实证结论（非迟到 status=完成 必填）：
# 凡 blocking > 0 必须附等长 blocking_items（每项必填 anchor/trigger_surface/scope_origin，可选单行 summary）：
# - anchor 须绑定契约或高危面标识：大写字母开头的前缀（可含大写字母、数字、下划线）加 -N，或 CN / IN / 高危面#N。N 为无前导零的正整数，如 AC-1、TE-2、SEC-1、ARCH_BOUNDARY-2、HR-6、C1、I9、高危面#6。
# - trigger_surface 仅允许：public_cli_or_api / external_untrusted_payload / normal_repo_workflow（排除面禁入 blocking）
# - scope_origin：R1 允许 r1_initial / r1_unfixed / r1_fix_regression / normal_entry_contract_miss；
#   round >= 2 或沿用原分支返工（attempt >= 2）启动限域锁，仅允许后三者（禁填 r1_initial）
# 每轮可填 at 或 completed_at 记录真实完成时间，须带时区，二者同时填写时须一致。省略时使用本次交回时间。
# 时间须从简报到各轮评审再到回执依次不早于前一项。多轮显式填写首轮时间时，首轮须早于第二轮和回执。
# reviews:
#   - round: 1
#     pass: false
#     blocking: 1
#     blocking_items:
#       - anchor: AC-1
#         trigger_surface: public_cli_or_api
#         scope_origin: r1_initial
#         summary: "阻塞事实与复现摘要"
#     summary: "第 1 轮评审发现 1 项阻塞"
#   - round: 2
#     pass: true
#     blocking: 0
#     summary: "第 2 轮复核清零通过"
# R1 申诉通道：路线 review_limit >= 2（或未设上限）且 round=1 遇违背设计/明确不防的阻塞项时，
# 可推分支并执行 loop pr create 锁定候选 PR，再填 status: 卡住、reason: 争议 并附 round=1 真实评审与反证直达完整权限独立裁决。
# 阶段 1 只需在正文写可行性、事实、涉及仓库、范围与风险，无需完整设计。
# 阶段 2 先跑 loop design-check --tier <档位> --file <设计文件>。
# 阶段 1、2 需要附设计时，优先在 loop receipt 命令中加 --design-file <设计文件>，避免 YAML 多行缩进错误。
# 如需内联设计，正文每行都要比 body: | 多缩进两格。
# design:
#   origin: "design.md"
#   body: |
#     # 需求设计正文
# 阶段 4 完成时必填 result（通过 / 有问题），有问题时附带 problems 列表：
# 在 checks 中按简报追加每个 TE，失败或未跑填 ok: false 和原因。以下为不同项的示例：
#   - {id: TE-1, ok: true, evidence: "实跑|rev2|打开列表，顺序正确"}
#   - {id: TE-2, ok: true, evidence: "复用|receipt:4#1|原基线 rev1，详情读取路径未变"}
# 实跑和扩验核实所测版本后，基线栏按简报完整填写，不能填修复前的版本或尚未合入的 PR 提交。
# 可复用项须核实原基线、证据和影响，来源照填简报。需重跑时改填 扩验|原因|基线|命令和结果。
# 无业务影响仅限测试、文档、构建，例：无业务影响|测试|仅修正夹具路径，未改断言|跑夹具单测并核对结果
# 验收须在本轮基线逐笔核实 CHANGE-1 等改动，填 实跑|基线|核实依据、命令和结果。
# 交付或修复简报列出 impact 时在 checks 追加该项，列全部直接和间接受影响编号，或填 核心|理由、不明|理由、全量|理由。
#   - {id: impact, ok: true, evidence: "TE-1,TE-3|列表和导出共用排序逻辑"}
# result: 通过
# problems:
#   - pid: P1
#     triage: 修
#     state: 待修
#     baseline: rel-1
#     repro: "完整复现步骤与现象"
#     smoke_repro: "修复时最小冒烟步骤（可选）"
#     repo: "owner/repo"
# 仅阶段 4/5 可报告已确认的主干合并冲突。阶段 5 标记 true 时，status 和 reason 都必须是卡住。
# mainline_conflict: true
# conflict_repo: "owner/repo"
# conflict_files: ["src/example.py"]
# 阶段 5 只读，不解冲突。附上线与回滚清单及目标分支、候选版本、改动范围、检查结果、合并方式。
# 阶段 6 先运行 loop retro validate，拟出仓草案另跑 loop retro redact --check，禁止执行 loop retro apply。
# 修复批次（3.修-B<k>）必填 fixes（清单内每个问题逐题标 修好 / 没修好）：
# fixes:
#   P1: 修好
# status=卡住 时填写 reason（卡住 / 争议 / 失败），正文必须写明尝试过什么；
# status=待确认 时填写 question、options（非空列表）、after_confirm（继续 / 完成）。
---

写明本次交付的核心变更、验证命令输出、产物链接或阻塞说明。
关联需求请写 `Loop: <主仓>#<号>`，严禁使用 `Closes/Fixes/Resolves #n`。
