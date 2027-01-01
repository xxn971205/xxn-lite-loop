---
# 推进路线（plan）模板：`loop record plan --issue <主仓>#<号> --file plan.md`
# “待您裁决”已答改计划或回需求规划时，加 --refs <等待提示中的本地 ask:待您裁决:… 键>，不要混入未答提问。
# 回需求规划须在 redo 中至少列出 "2"、"4"，且 stages 中 "2" 在 "4" 前。
# 也支持传入纯 JSON 对象文件（以 `{` 开头）。
# 注意：`stages` 每项必须是包含 id / name / task / done_when 的完整对象。
# 用 loop desktop verification-preview --issue team/app#12 --schema desktop.v1 --json --plan-stdin 只读试算，引用放 refs。
# 阶段 "4" 可加 full_retest: true 要求新简报全验，已完成时须同时重开 "4"。
# 说明：
# - 零 preferences.yaml 时，填好 `tier` 后引擎按档位预设自动补齐未声明的 gates/confirm/retro/prod_verify/mainline_merge/review_limit；
# - 叠加优先级：档位预设 < 个人 YAML 显式键 < 工程 YAML 显式键 < plan 显式键；
# - `mainline_merge: true` 用于不含阶段 "5" 的直行路线，阶段全部完成后由调度自动发起主干合并确认并校验真实落盘；
# - 当路线不含阶段 "4" 时，交付简报会自动附带测试期望（TE）全文，`done_when` 必须逐条对应 TE 防止漏验。
# 仅为配置了 tracks 的参与仓填写 repo_tracks。未配置的仓库沿用平台默认分支。
# repo_tracks:
#   org/service:
#     track: stable
#     base_branch: source/v1
#     test_branch: qa/v1
#     release_branch: publish/v1
# 多轨道且无 default_track 时必填 track。没有默认起点时必填 base_branch。
# 省略 test_branch 沿用 default_test，显式填 null 关闭测试合入。
# 省略 release_branch 依次取 default_release、base_branch。测试分支不能与起点或发布分支同名。
# 基线切出或交付、修复简报发出后，重规划须保持该仓起点不变。
version: 1
tier: 直行
# 示例 1（直行快车道：单干活单元 3.1 + mainline_merge: true，按需可追加阶段 4）：
stages:
  - id: "3.1"
    name: "核心实现"
    task: "实现目标功能，逐条对照测试期望（TE）自测验证并完成独立评审"
    done_when:
      - "TE-1：核心功能行为与验收标准一致（附真实运行证据）"
      - "定向单测与快速门禁全部通过"
      - "独立评审零阻塞"
mainline_merge: true
gates:
  进入需求规划: 自动
  进入阶段交付: 自动
  进入环境验证: 自动
  进入上线准备: 自动
confirm:
  承接: 关
  需求设计: 关
  确认开工: 关
  合并进基线: 关
  合并主分支: 开
retro: false
prod_verify: false
review_limit: 3

# 示例 2（定型完整路线，整体替换上方示例，默认在需求设计、进入环境验证、合并主分支时等确认）：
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
#     task: "首次全量验收，修复后按环境验证方法论确定复验范围，逐条核对测试期望（TE）并记录问题闭环"
#     done_when:
#       - "全部 TE 通过且待修问题清零"
#   - id: "5"
#     name: "上线准备"
#     task: "核对主干合并差异、检查清单与发布回滚方案"
#     done_when:
#       - "主干差异核对完成且发布检查清单全部满足"
# gates:
#   进入需求规划: 自动
#   进入阶段交付: 自动
#   进入环境验证: 停
#   进入上线准备: 自动
# confirm:
#   承接: 关
#   需求设计: 开
#   确认开工: 关
#   合并进基线: 关
#   合并主分支: 开
# retro: false
# prod_verify: false
# review_limit: 2
# 实证路线改填 tier: 实证，省略上述策略字段即可使用从严预设，默认开启复盘。
---

说明本次推进路线的分档理由、阶段划分依据与确认节点安排。
可用 `loop template plan --validate --file plan.md` 做离线格式校验。
