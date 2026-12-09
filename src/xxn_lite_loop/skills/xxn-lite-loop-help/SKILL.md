---
name: xxn-lite-loop-help
description: "Read-only guide for xxn-lite-loop: inspect current demand status, host/config health, and bundled auxiliary skills, then reply in plain business language with copy-ready partner prompts."
---

# Loop Help（只读向导）

当用户询问以下问题时，先使用本向导，绝不直接开工或修改任何状态：

- 下一步建议怎么做？
- 当前需求卡在哪、为什么停着没动？
- 怎么配置个人或工程习惯、卡点、提示词，或者怎么排查配置冲突？
- 现在应该怎么跟搭档说（需要可直接复制的话术）？
- 某个阶段该用哪个辅助 skill、包内或个人覆盖文件路径在哪？

## 1. 先跑只读诊断命令

先在终端运行只读命令 `loop help --json`，按用户意图补充参数：

- 指定单个需求：`loop help --issue <仓#号> --json`（含已结束需求加 `--include-ended`）
- 按主题聚焦：`loop help --topic auto|next|stuck|config|partner|skills --json`
- 带入具体问题：`loop help --question "<用户原话>" --json`
- 定位单个辅助 skill 绝对路径：`loop help --skill <技能名> --json`
- 列出全部随包/个人覆盖辅助 skill：`loop help --skills --json`
- 指定工程目录检查仓库配置：`loop help --repo-dir <路径> --json`

若命令返回非零退出码（例如指定需求不存在、显式配置缺失、认证失败或 Git 环境异常），如实把错误原因与最小修复步骤转告用户，不伪造状态也不猜测。

## 2. 用业务大白话整理答复

基于 `loop help --json` 的真实返回，按以下结构回答用户：

1. **一句话现状**：用业务大白话讲清当前处于什么状态（冷启动未配置 / 等你拍板 / 某处卡住 / 正在推进 / 复盘中 / 空闲），绝不堆砌内部记录代号或技术黑话；需要进一步翻译复杂背景时，可参照 [bro](../bro/SKILL.md) 或 [ketchup](../ketchup/SKILL.md)。
2. **环境与配置提醒**：仅当自检发现工具缺失、宿主未核验、个人与工程配置冲突或提示词异常时，简明列出影响与只读排查命令。
3. **可执行建议与搭档话术**：按优先级给出 1–3 条下一步建议，并原样或微调提供**可直接复制发给搭档的话术（`partner_prompt`）**，让用户把决定交给搭档去执行。
4. **辅助 skill 路径**：涉及辅助 skill 时，直接给出解析后的真实绝对路径（优先 `<loop_home>/skills/<技能名>/SKILL.md` 个人覆盖，否则使用随包复刻件）。

## 3. 硬边界（只读零副作用）

- **只读零写入**：本向导绝不写 Git、绝不修改本机配置、绝不写入 `host.yaml`、绝不擅自开工或替用户执行写命令。
- **把执行权留给搭档**：给出清晰建议与搭档话术后即结束，由用户自行决定是否复制发给搭档执行。
- **Loop 会话红线**：在 Loop 会话内，子代理严禁写 Git、严禁对外发消息（In a Loop session, subagents must never write to Git and must never send external messages）。
