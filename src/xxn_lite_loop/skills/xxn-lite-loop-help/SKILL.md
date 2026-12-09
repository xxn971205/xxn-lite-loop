---
name: xxn-lite-loop-help
description: "Read-only guide for xxn-lite-loop: inspect current demand status, host/config health, and bundled auxiliary skills, then reply in plain business language with copy-ready partner prompts."
---

# Loop Help（只读向导）

当用户询问以下问题时，先使用本向导，绝不直接开工或修改任何状态：

- 下一步建议怎么做？
- 本机或当前仓库有没有完成初始化和接入？
- 当前需求卡在哪、为什么停着没动？
- 怎么配置个人或工程习惯、卡点、提示词，或者怎么排查配置冲突？
- 现在应该怎么跟搭档说（需要可直接复制的话术）？
- 某个阶段该用哪个辅助 skill、随包或个人覆盖文件路径在哪？

## 1. 先跑只读诊断命令

先在终端运行只读命令 `loop help --json`，按用户意图补充参数：

- 指定单个需求：`loop help --issue <仓#号> --json`（含已结束需求加 `--include-ended`）
- 按主题聚焦：`loop help --topic auto|next|stuck|config|partner|skills --json`
- 带入具体问题：`loop help --question "<用户原话>" --json`
- 定位单个辅助 skill 绝对路径：`loop help --skill <技能名> --json`
- 列出全部随包或个人覆盖辅助 skill：`loop help --skills --json`
- 指定工程目录检查仓库配置：`loop help --repo-dir <路径> --json`

消费契约：`loop help --json` 为纯增字段契约（`schema_version=1`），**消费方必须忽略未知字段**，只读取本向导关心的字段。

若命令返回非零退出码（例如指定需求不存在、显式配置缺失、认证失败、网络限流或 Git 环境异常），如实把错误原因与输出里的“下一步”转告用户，不伪造状态也不猜测；用户需要接入仓库时可提示改跑离线只读命令 `loop init --dry-run --json`（若刚用 `--repo-dir <路径>` 指定了目标仓，继续带上相同路径：`loop init --dry-run --json --repo-dir <路径>`）。

## 2. 按状态字段组织只读答复

基于 `loop help --json` 返回的 `entry_mode`、`onboarding_state`、`work_state`、`pending_setup`、`next_steps`、`recommendations` 与 `skills`，用业务大白话答复用户，绝不堆砌内部记录代号或技术黑话；需要进一步翻译复杂背景时，可参照 [bro](../bro/SKILL.md) 或 [ketchup](../ketchup/SKILL.md)。

### 2.1 按 `entry_mode` 确定主线

- `bootstrap_machine`（对应 `onboarding_state=machine_cold`，本机体检未通过或尚未完成本机初始化）：先讲清本机卡在哪一项，给出只读排查命令 `loop doctor --format text` 与发给搭档的本机初始化话术；需要向用户说明当前工具能力时，必须用业务大白话解释支持项与缺失时的降级影响，不直接抛内部能力编号。
- `onboard_repo`（对应 `onboarding_state` 为 `repo_unregistered` 或 `repo_half_configured`）：说明当前仓库是未登记、已有团队提示文件可沿用验证命令，还是已登记但本地路径待更新；给出只读预览命令 `loop init --dry-run`（若刚通过 `--repo-dir <仓库路径>` 指定了目标仓，继续带上与 `onboarding.repo.repo_dir` 一致的路径：`loop init --dry-run --repo-dir <仓库路径>`；当前不在任何仓库内且未指定路径时，先运行 `loop help --repo-dir <仓库路径>`）与发给搭档的接入话术。
- `attend_work`（对应 `work_state` 为 `waiting_user` 或 `blocked`）：优先把等你拍板的确认要点或阻塞原因翻译成业务大白话，按 `recommendations` 给出 1 到 3 条建议及可直接复制发给搭档的话术（`partner_prompt`）。
- `fast_lane`（对应 `onboarding_state=ready` 且 `work_state` 为 `idle`、`running`、`retro` 或 `unknown`）：用一句话说明当前需求进展或空闲状态，给出第一条建议动作与搭档话术，不冗长复述。
- 仅查技能模式（指定 `--skill` 或 `--skills` 且未指定需求或配置目标时，`entry_mode` 与 `onboarding_state` 为 `null`，`work_state` 为 `unknown`）：直接返回解析后的辅助 skill 绝对路径与来源（优先 `<loop_home>/skills/<技能名>/SKILL.md` 个人覆盖，否则随包默认件）。

### 2.2 统一收口项

1. **环境与配置提醒**：仅当 `doctor_summary` 或 `config_summary` 发现工具缺失、宿主未核验、配置冲突或提示词异常时，简明说明影响与只读排查命令。
2. **结构化 `next_steps`**：按 `next_steps` 顺序转述可执行命令与原因；凡是 `writes` 为 `true` 的命令，必须明确标出“会写入”并交由用户决定是否让搭档执行。
3. **非阻塞 `pending_setup` 提醒**：若 `pending_setup` 非空（例如 `bootstrap_machine`、`onboard_repo`、`rename_skill_override`），在答复末尾用一句话提醒一次，不打断当前主线；出现 `rename_skill_override` 时，提示用户把个人目录 `<loop_home>/skills/` 下的旧名覆盖目录手动改名为 `xxn-lite-loop-help`。

## 3. 硬边界（只读零副作用）

- **只读零写入**：本向导绝不写 Git、绝不修改本机配置、绝不写入 `host.yaml`、绝不擅自开工或替用户执行写命令。
- **把执行权留给搭档**：给出清晰建议与搭档话术后即结束，由用户自行决定是否复制发给搭档执行。
- **Loop 会话红线**：在 Loop 会话内，子代理严禁写 Git、严禁对外发消息（In a Loop session, subagents must never write to Git and must never send external messages）。
