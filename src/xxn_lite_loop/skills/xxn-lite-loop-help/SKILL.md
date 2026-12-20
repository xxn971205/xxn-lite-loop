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
- 当前是不是最新版本、命令行和技能目录版本是否一致，或者新版改了什么？

## 1. 先跑只读诊断命令

先在终端运行只读命令 `loop help --json`，按用户意图补充参数：

- 指定单个需求：`loop help --issue <仓#号> --json`（含已结束需求加 `--include-ended`）
- 按主题聚焦：`loop help --topic auto|next|stuck|config|partner|skills --json`
- 带入具体问题：`loop help --question "<用户原话>" --json`
- 定位单个辅助 skill 绝对路径：`loop help --skill <技能名> --json`
- 列出全部随包或个人覆盖辅助 skill：`loop help --skills --json`
- 指定工程目录检查仓库配置：`loop help --repo-dir <路径> --json`
- 查看当前命令行版本或追问新版发布内容：`loop --version`、`loop-install --changelog --no-cache`（若仅离线查阅随包更新日志可改用 `loop-install --changelog --offline`，按版本区间筛选可补充 `--from <旧版本> --to <新版本>` 或 `--json`）

消费契约：`loop help --json` 为纯增字段契约（`schema_version=1`），**消费方必须忽略未知字段**，只读取本向导关心的字段。

若命令返回非零退出码（例如指定需求不存在、显式配置缺失、认证失败、网络限流或 Git 环境异常），如实把错误原因与输出里的“下一步”转告用户，不伪造状态也不猜测；用户需要接入仓库时可提示改跑离线只读命令 `loop init --dry-run --json`（若刚用 `--repo-dir <路径>` 指定了目标仓，继续带上相同路径：`loop init --dry-run --json --repo-dir <路径>`）。

## 2. 按状态字段组织只读答复

基于 `loop help --json` 返回的 `entry_mode`、`onboarding_state`、`work_state`、`pending_setup`、`update_summary`、`next_steps`、`recommendations` 与 `skills`，用业务大白话答复用户，绝不堆砌内部记录代号或技术黑话；需要进一步翻译复杂背景时，可参照 [bro](../bro/SKILL.md) 或 [ketchup](../ketchup/SKILL.md)。

### 2.1 按 `entry_mode` 确定主线

- `bootstrap_machine`（对应 `onboarding_state=machine_cold`，本机体检未通过）：先讲清本机卡在哪一项，给出只读排查命令 `loop doctor --format text` 与发给搭档的修复话术。
- `onboard_repo`（对应 `onboarding_state` 为 `repo_unregistered` 或 `repo_half_configured`）：说明当前仓库是未登记、已有团队提示文件可沿用验证命令，还是已登记但本地路径待更新；给出只读预览命令 `loop init --dry-run`（若刚通过 `--repo-dir <仓库路径>` 指定了目标仓，继续带上与 `onboarding.repo.repo_dir` 一致的路径：`loop init --dry-run --repo-dir <仓库路径>`；当前不在任何仓库内且未指定路径时，先运行 `loop help --repo-dir <仓库路径>`）与发给搭档的接入话术。
- `attend_work`（对应 `work_state` 为 `waiting_user` 或 `blocked`）：优先把等你拍板的确认要点或阻塞原因翻译成业务大白话，按 `recommendations` 给出 1 到 3 条建议及可直接复制发给搭档的话术（`partner_prompt`）。
- `fast_lane`（对应 `onboarding_state=ready` 且 `work_state` 为 `idle`、`running`、`retro` 或 `unknown`）：用一句话说明当前需求进展或空闲状态，给出第一条建议动作与搭档话术，不冗长复述。
- 仅查技能模式（指定 `--skill` 或 `--skills` 且未指定需求或配置目标时，`entry_mode` 与 `onboarding_state` 为 `null`，`work_state` 为 `unknown`）：直接返回解析后的辅助 skill 绝对路径与来源（优先 `<loop_home>/skills/<技能名>/SKILL.md` 个人覆盖，否则随包默认件）。

### 配置问题怎么讲

运行 `loop help --topic config --json`。先说明不写个人偏好也能使用，再根据 `config_summary` 解释用户关心的字段。

真实平台默认读 Loop 主目录的 `.loop-config.json`。离线测试默认读当前目录同名文件。指定 `--config` 或 `LOOP_CONFIG` 时以指定文件为准。

| 基础设施字段 | 告诉用户什么 |
| --- | --- |
| `forge`、`host`、`owner` | 连接哪种托管平台、哪个站点，用哪个账号识别记录。 |
| `repos`、`repos_config` | 管哪些仓库，每个仓库的本地目录、平台和合并设置是什么。 |
| `required_ci`、`allow_no_ci` | 合并前要通过哪些检查。只有分支无保护、无必需检查且确实没有检查结果时，后者才允许放行。 |
| `merge_method`、`allow_mainline_merge` | 怎样合并、是否允许代合主干。默认人工合入。代合还要本次确认明确授权且候选版本一致。 |

个人偏好在 `<loop_home>/preferences.yaml`，工程偏好在 `<repo>/.xxn-loop/preferences.yaml`。同一字段以工程设置为准，其次用个人设置，最后用内置默认值。

- `confirm` 选哪些节点等你确认，合主干必须确认。`gates` 选进入阶段时自动继续还是停下。`review_limit` 限制每个单元的评审轮数。
- `models` 和 `concurrency` 只能配在个人文件里，分别决定角色用什么模型、同时能开多少会话。按 `models_overview` 说明 12 个外环槽位和 1 个可选内环槽位的来源和候选数。`models.subagent` 仅供本机承接、规划、交付和修复的子代理使用。阶段 1 至 5 单独配置时整槽覆盖 `stage`，未配时沿用它。修复、裁决、跟进、复盘、巡检和调度未配时直接用宿主默认。候选可写用途，编码与验收可选不同厂商。核对具体名称用 `loop config show`，答复里不复述模型名。
- 从 `config_summary.effective_summary.concurrency` 读取并发上限。`max_mainline_sessions` 限制全机主线会话数，`max_group_mainline_sessions` 分别限制每个工程组或未分组单仓。共享仓须同时满足所属各组的上限。`max_follow_sessions` 单独限制全机跟进会话数。各项填正整数，默认 `null` 表示不限。两层主线上限都设置时，单组上限不能超过全机上限。
- `patrol` 控制巡检间隔和提醒阈值，`follow` 控制跟进时段和频率。`prod_verify` 决定是否上线后验证，`retro` 决定是否收尾复盘。
- 按 `deprecation_notices` 说明哪些旧键已合并，例如测试期望随需求设计一起确认。用 `loop config check --json` 核对冲突。`optional_suggestions` 只列按需建议。

可直接发给搭档的话术

> 请帮我核对这个仓库用的配置文件和主干合并条件。列出个人与工程设置冲突的地方，说明哪项生效，先不要改文件。

> 请按编码和验收用不同厂商、巡检和调度优先节省用量的思路，给我一份个人偏好草案。标明哪些阶段沿用默认模型，等我确认后再保存。

### 2.2 统一收口项

1. **环境与配置提醒**：仅当 `doctor_summary` 或 `config_summary` 发现工具缺失、配置冲突、旧 JSON 偏好残留或提示词异常时，简明说明影响与只读排查命令。
2. **结构化 `next_steps`**：按 `next_steps` 顺序转述可执行命令与原因；凡是 `writes` 为 `true` 的命令，必须明确标出“会写入”并交由用户决定是否让搭档执行。
3. **非阻塞 `pending_setup` 提醒**：若 `pending_setup` 非空（例如 `bootstrap_machine`、`onboard_repo`、`rename_skill_override`），在答复末尾用一句话提醒一次，不打断当前主线；出现 `rename_skill_override` 时，提示用户把个人目录 `<loop_home>/skills/` 下的旧名覆盖目录手动改名为 `xxn-lite-loop-help`。
4. **非阻塞版本与漂移提醒（`update_summary`）**：读取 `loop help --json` 中只读、零网络、零写入的 `update_summary`，不打断当前主线。
   - 若 `update_summary.update_available` 为 `true`，在答复末尾用一句话提醒发现新版本（对照 `current_version` 与 `latest_version`），给出 `loop-install --changelog` 查看发布内容与 `loop-install --upgrade --dry-run` 预览升级。
   - 若 `update_summary.skill_drifts` 中存在 `status` 为 `drift`、`missing` 或 `legacy` 的目录项，用一句话说明对应技能目录与当前命令行版本不一致、未安装或残留旧版 v2 目录；普通目录可提示交由搭档运行 `loop-install --target <目录>`（会写入）同步或清理，若该项带 `manual_cleanup_reason`（符号链接或 Git 检出）则明确说明安装器不会自动清理、需手动处理；若给出 `loop-install` 或 `loop-install --upgrade` 等写入命令，必须标明“会写入”并留给用户决定。
   - 若用户追问新版改了什么或发布内容，运行 `loop-install --changelog --no-cache`（离线场景用 `loop-install --changelog --offline`）读取真实发布说明后用大白话转述，不猜测未查到的改动。

## 3. 硬边界（只读零副作用）

- **只读零写入**：本向导绝不写 Git、绝不修改本机配置、绝不擅自开工或替用户执行写命令。
- **把执行权留给搭档**：给出清晰建议与搭档话术后即结束，由用户自行决定是否复制发给搭档执行。
- **Loop 会话红线**：在 Loop 会话内，子代理严禁写 Git、严禁对外发消息（In a Loop session, subagents must never write to Git and must never send external messages）。
