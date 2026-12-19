---
# 确认答复（confirm）模板：`loop record confirm --issue <主仓>#<号> --key confirm:<对应ask的local_key> --refs <对应ask的local_key> --file confirm.md`
# 也支持传入纯 JSON 对象文件（以 `{` 开头）。
# 注意：公共字段 by 由脚本自动填写，禁止在文件中手动填写 by。
#
# 模式 1（默认：人工同意 / 普通卡点或用户在平台自行合并主干）：
decision: 同意
answer: "已核对范围、检查结果与风险说明，同意继续推进。"

# 模式 2（受控代合：仅限主干合并确认且用户明确授权由 Loop 代合时使用，须绑定完整 targets 快照）：
# decision: 同意
# answer: "已核对目标分支、候选版本、改动范围、检查结果与合并方式，授权代合主分支。"
# 受控代合须在本次确认中写明 `delegate_merge: true`，并在生效配置的 `repos_config.<目标仓>` 下显式设置 `allow_mainline_merge: true`（默认关闭）。真实平台默认读 Loop 主目录的 `.loop-config.json`，FakeForge 离线测试默认读当前目录同名文件。指定 `--config` 或 `LOOP_CONFIG` 时以指定文件为准。
# delegate_merge: true
# targets:
#   owner/repo:
#     base_branch: main
#     head: "0123456789abcdef0123456789abcdef01234567"

# 模式 3（拒绝并附带问题说明：拒绝后如需转修复，可配合 `loop record problem` 补充待修问题）：
# decision: 拒绝
# answer: "暂不通过：1) 接口边界错误码未覆盖空输入；2) 请补齐对应单测后再提交复核。"

# 模式 4（固定选项提问，如待您裁决 / 入口重问）：
# choice: "返工"
# answer: "按方案一返工处理，优先修掉阻塞项。"
---

补充说明用户确认或拒绝的具体意见与后续要求。
可用 `loop template confirm --validate --file confirm.md` 做离线格式校验。
