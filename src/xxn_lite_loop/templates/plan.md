---
# 推进路线（plan）模板：`loop record plan --issue <主仓>#<号> --file plan.md`
# 也支持传入纯 JSON 对象文件（以 `{` 开头）。
# 注意：`stages` 每项必须是包含 id / name / task / done_when 的完整对象。
version: 1
tier: 直行
# 示例 1（直行快车道：直接阶段交付 3.1，按需配阶段 4 环境验证）：
stages:
  - id: "3.1"
    name: "核心实现"
    task: "实现目标功能并补齐自动化单测与独立评审"
    done_when:
      - "核心功能行为与验收标准一致"
      - "定向单测与快速门禁全部通过"
      - "独立评审零阻塞"
  - id: "4"
    name: "环境验证"
    task: "在目标环境逐条核验测试期望（TE）并给出真实运行证据"
    done_when:
      - "所有测试期望（TE）逐条实测通过"
gates:
  进入需求规划: 自动
  进入阶段交付: 自动
  进入环境验证: 自动
  进入上线准备: 自动
confirm:
  承接: 关
  需求设计: 关
  测试期望: 关
  确认开工: 关
  合并进基线: 关
  合并主分支: 开
retro: false
prod_verify: false
review_limit: 3

# 示例 2（定型/实证完整多阶段路线，可按需替换上方 stages/gates/confirm）：
# version: 1
# tier: 定型
# stages:
#   - id: "1"
#     name: "需求承接"
#     task: "澄清业务边界、影响范围与验收标准"
#     done_when:
#       - "需求目标、做/不做与 AC 清晰无歧义"
#   - id: "2"
#     name: "需求规划"
#     task: "输出完整设计文档、测试期望（TE）与阶段拆分"
#     done_when:
#       - "设计文档通过 loop design-check 校验"
#       - "每条 AC 均被对应 TE 覆盖"
#   - id: "3.1"
#     name: "模块一交付"
#     task: "完成模块一代码改动与自测"
#     done_when:
#       - "模块一单测通过且独立评审零阻塞"
#   - id: "3.2"
#     name: "模块二交付"
#     task: "完成模块二联调与回归验证"
#     done_when:
#       - "模块二单测与集成测试通过且独立评审零阻塞"
#   - id: "4"
#     name: "环境验证"
#     task: "按测试期望（TE）逐条验收并记录问题闭环"
#     done_when:
#       - "全部 TE 通过且待修问题清零"
#   - id: "5"
#     name: "上线准备"
#     task: "核对主干合并差异、检查清单与发布回滚方案"
#     done_when:
#       - "主干差异核对完成且发布检查清单全部满足"
# gates:
#   进入需求规划: 停
#   进入阶段交付: 停
#   进入环境验证: 停
#   进入上线准备: 停
# confirm:
#   承接: 开
#   需求设计: 开
#   测试期望: 开
#   确认开工: 开
#   合并进基线: 开
#   合并主分支: 开
# retro: true
# prod_verify: false
# review_limit: 3
---

说明本次推进路线的分档理由、阶段划分依据与确认节点安排。
可用 `loop template plan --validate --file plan.md` 做离线格式校验。
