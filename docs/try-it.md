# 上手指南：Day-0 / Day-1 / Day-N (v4.0.0)

本指南按实际使用阶段分为三部分：Day-0 本机安装与初始化、Day-1 仓库首次接入与多仓绑定、Day-N 日常推进与只读向导。全程支持零个人配置开箱使用。

## Day-0：本机安装与初始化

### 1. 前置条件与安装

前置条件：Git、已登录的 `gh`（GitHub）或 `glab`（GitLab），以及 `uv`（若本机没有系统 `python3`，`uv` 会自动托管所需 Python 运行时）。

**免克隆安装（推荐，macOS / Linux / Windows 通用）**：直接通过 `uv` 安装命令行工具，再先预览、后注册技能（也可以直接把 [README.md](../README.md) 中的“让 Agent 帮你装”提示词发给 Agent 执行）：

```bash
uv tool install --force --reinstall git+https://github.com/xxn971205/xxn-lite-loop.git
loop-install --dry-run
loop-install
```

如需指定非默认技能目录（默认 `~/.agents/skills`）或同时注册 25 个随包辅助技能，可在 `loop-install` 后追加 `--target <目录>` 或 `--with-helper-skills`。

**离线或受限网络兜底**（完全离线环境需预先准备兼容的 Python `>=3.11` 运行时）：

- **仅有本地 `.whl` 文件（免源码目录，无需构建依赖，macOS / Linux / Windows 通用）**：直接安装 wheel 后运行 `loop-install` 注册随包技能：

```bash
uv tool install --force --reinstall ./xxn_lite_loop-4.0.0-py3-none-any.whl
loop-install --dry-run
loop-install
```

- **完整本地源码目录（含 `SKILL.md` 与 `src/xxn_lite_loop/skills/`）**：进入已获取的源码目录后运行离线脚本。若处于完全离线且 `uv` 缓存不含构建依赖 `hatchling` 的环境，必须额外传入 `--wheel <本地.whl路径>`（Windows 为 `-Wheel <本地.whl路径>`），或提前预备包含 `hatchling` 的 `uv` 缓存：

```bash
# macOS / Linux（在本地源码目录内执行；离线且无 hatchling 缓存时追加 --wheel ./xxn_lite_loop-4.0.0-py3-none-any.whl）
bash install.sh --dry-run
bash install.sh
```

```powershell
# Windows（PowerShell，在本地源码目录内执行；离线且无 hatchling 缓存时追加 -Wheel .\xxn_lite_loop-4.0.0-py3-none-any.whl）
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

安装完成后，运行 `loop --version` 和 `loop --help` 确认全局命令可用。

**隔离试跑与影响范围说明**：

- `XXN_LOOP_HOME` 只隔离**运行期**的 Loop 根目录（本机配置、本地更新缓存与运行状态），**不会**隔离全局工具安装（`uv tool install --force --reinstall`）与默认技能目录写入。
- **不触碰日常配置与全局安装目录的隔离试跑（推荐）**：不运行全局安装，在临时克隆目录内将 `XXN_LOOP_HOME` 指向 `<临时目录>` 并通过 `uv run loop ...` 试跑。`uv run` 会在该临时克隆目录内创建 `.venv/` 并使用本机 `uv` 缓存，试跑结束后直接删除该临时克隆目录与 `<临时目录>` 即可清掉试跑目录（本机 `uv` 缓存会照常保留）：

```bash
# macOS / Linux
XXN_LOOP_HOME="$(mktemp -d /tmp/xxn-loop-try.XXXXXX)" uv run loop doctor --format text
```

```powershell
# Windows（PowerShell）
$env:XXN_LOOP_HOME = Join-Path $env:TEMP "xxn-loop-try"
uv run loop doctor --format text
```

- **单独预览或隔离技能目录写入**：如需检验技能注册效果而不改动默认技能目录，可对 `loop-install` 传 `--target <临时目录>` 并先加 `--dry-run` 预览（离线脚本对应为 `--target <临时目录>` / `-Target <临时目录>`，若同时不想改动全局 `uv` 工具，再配合 `--skip-tool-install` / `-SkipToolInstall`）。

### 2. 环境体检与守门脚本

先运行纯只读体检并获取守门脚本路径：

```bash
loop doctor --format text
loop guard --print-hook-paths
```

预期结果：`loop doctor --format text` 输出本机环境检查项、命令行工具与守门脚本状态以及末尾的 `下一步：` 提示；`loop guard --print-hook-paths` 输出与当前系统对应的 `loop-guard.sh` 或 `loop-guard.ps1` 路径以及支持的协议清单（`protocols`），供你按当前工具的命令前拦截协议挂载。安装或确认初始化后，优先选用 `<loop_home>/hooks/` 中与随包内容一致的稳定副本。脚本已同步不代表宿主已挂载。

**守门协议选择与挂载建议**：

- **协议选择**：正式挂钩时显式传入 `--protocol`（也可通过环境变量 `XXN_LOOP_GUARD_PROTOCOL` 指定；默认 `auto` 仅作兼容兜底；完整 stdin JSON 协议示例亦可见 `loop guard --help`）：
  - 工具按退出码判定拦截（退出码 `0` 放行、`2` 拦截且要求放行 stdout 洁净）时，挂 `--protocol exit-code`；宿主中立 stdin JSON 示例：`{"hook_event_name": "PreToolUse", "tool_name": "shell", "cwd": "/path/to/managed/dir", "tool_input": {"command": "git push --force origin main"}}`；
  - 工具要求退出码 `0` 且通过标准输出决策 JSON（`{"decision":"allow"}` / `{"decision":"deny","reason":"..."}`）判定拦截时，挂 `--protocol decision-json`；含外仓 `workspacePaths` 零 Python 快路径示例：`{"hookEventName": "pre_tool_use", "workspacePaths": ["/path/to/outside-repo"], "toolCall": {"name": "shell", "args": {"CommandLine": "git status", "Cwd": "/path/to/outside-repo"}}}`；
  - Windows PowerShell 挂钩请使用 `-NoProfile -ExecutionPolicy Bypass -File <loop-guard.ps1路径> --protocol <exit-code|decision-json>`，不要使用 `-Command` 拼接；
  - 守门超时预算可通过 `XXN_LOOP_GUARD_TIMEOUT_SECONDS` 调整（默认 `8` 秒）：内部截止时间先触发并拒绝；外层超时会强杀进程树，Loop 目录内或有显式会话根时拒绝，外仓放行。
- **缺失 `loop` 时的降级兜底与挂载建议**：当非交互终端找不到可执行 `loop` 或其异常退出时，薄壳守门会先检查是否携带 `--session-root` / `XXN_LOOP_SESSION_ROOT` 或当前物理工作目录是否落入 Loop 根目录（默认 `~/.xxn-loop`）：在 Loop 根目录内或携带显式会话根时继续按协议 fail-closed（`exit-code` 返回退出码 `2`，`decision-json` 返回拒绝决策 JSON）；确认位于 Loop 根目录外仓时则按协议放行（`exit-code` 静默退出码 `0`，`decision-json` 返回 `{"decision":"allow"}`），不会误伤普通外仓。为确保正常路径始终走完整 C8 作用域解析，启用全局挂载前仍建议确认非交互终端可直接执行 `loop --version`（或按需挂载到对应工作区配置）。
- **定位说明**：守门脚本的目标是防止协作会话在日常执行中跑偏（如误推受保护分支、越权直连写平台接口或偏离角色目录），并非替代操作系统沙箱隔离恶意对手。
- **工作区认领与已登记主检出的残余风险边界（D2.5）**：已登记主检出（要求显式配置 `_repos_source == "explicit"` 并命中 `repos` 或 `local_path`，按静态「命令 + 参数 → 角色」表放行管理命令且保持 `user_authorized=False`）与 worktree 认领边界所解决的是「单元会话在自己的 linked worktree 里被当成外部终端」（以及把未登记外仓误当已登记主检出）；该机制并非操作系统沙箱，**不宣称可彻底阻断所有目录切换**——若会话手动 `cd` 切回已登记主检出目录，其残余风险由**远端分支保护**、**精确 head SHA 原子合并校验**以及**用户确认记录（`confirm` / `plan_sha256` 审批单）**共同兜底。

#### 命令行客户端挂载示例（可选）

如果客户端支持 `PreToolUse`、通过标准输入传入 JSON，并按退出码决定是否执行命令，可按下例挂载。先运行 `loop guard --print-hook-paths`，用返回的绝对路径替换示例路径。按系统选一份，将配置合并到客户端配置目录下的 `hooks.json` 或 `settings.json`。文件名和字段以客户端支持的格式为准。

macOS 或 Linux 使用 `posix` 路径。

```json
{
  "hooks": {
    "PreToolUse": [{
      "hooks": [{
        "type": "command",
        "command": "\"/home/user/.xxn-loop/hooks/loop-guard.sh\" --protocol exit-code"
      }]
    }]
  }
}
```

Windows 使用 `powershell` 路径。写入 JSON 时把路径中的每个反斜杠写成 `\\`。

```json
{
  "hooks": {
    "PreToolUse": [{
      "hooks": [{
        "type": "command",
        "command": "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"C:\\Users\\user\\.xxn-loop\\hooks\\loop-guard.ps1\" --protocol exit-code"
      }]
    }]
  }
}
```

客户端传入的顶层 `cwd` 是会话目录。命令的实际工作目录可在 `tool_input` 或 `toolCall.args` 中用 `Cwd`、`cwd`、`workdir` 或 `working_directory` 指定。除小写 `cwd` 外，其余三个别名也可以写在顶层。守门脚本以会话目录为基准解析相对路径。多个命令目录别名指向不同目录时，脚本会拦截这次冲突并返回退出码 `2`。

如果客户端还要求在 `config.toml` 中开启 Hook，可合并下例的 `[features]` 设置。需要让子代理继续分派任务时，再按客户端的层数计算方式设置 `[agents]`。示例将子代理嵌套上限设为 3 层。已有同名配置段时只更新对应的键。

```toml
[features]
hooks = true

[agents]
max_depth = 3
```

### 3. 个人偏好：零配置启用或按模板选配

- **零配置启用（推荐）**：无需创建个人偏好文件，直接进入 Day-1。
- **按模板选配**：运行 `loop config template --scope personal` 获取与 `config_schema.py` 同源的带注释模板（`models` 包含 `stage`、`intake`、`planning`、`delivery`、`verification`、`release`、`fix`、`ruling`、`follow`、`retro`、`patrol`、`scheduler` 共 12 个外环槽位，另有 1 个可选内环槽位 `subagent`：`stage` 为 5 个子阶段兜底、非阶段 6 角色严格零回退；每槽留 `null` 沿用默认，也可填单字符串或非空有序候选池，候选项兼容纯字符串与 `{model, use}` 对象），备份已有文件后再将你明确要改的项写入 `<loop_home>/preferences.yaml`，写完运行 `loop config check --json` 校验通过即可。`subagent` 的具体候选仅在本机配置和承接、规划、交付、修复的 `--bundle` 中可见。外环调度与唤醒会向消费端透传首选 `model` 及候选池 `model_candidates`，内置默认规则为：带 `use` 用途说明且与当前卡点/阶段/任务明显匹配时优先选用，否则按列表顺位首选，不可用或额度耗尽按池内剩余顺位降级，严禁越权调用池外模型，全池不可用则停止启动并告知搭档/用户。

## Day-1：仓库首次接入、重入幂等与多仓绑定

### 1. 先预览，再只回答必须回答的问题

进入已配置 `origin` 远端的 Git 仓库（支持 GitHub 与 GitLab），先运行只读预览：

```bash
loop init --dry-run --json
```

人读查看也可以运行 `loop init --dry-run`。该命令不落盘，会扫描 `origin`、默认分支、CI 文件以及仓库内已有的 `.xxn-loop/hints.md`，并在 JSON 中返回：

- `registration`：当前登记状态（`unregistered` / `unbound` / `registered`）、仓库清单变化与 `noop` 标志。
- `known`：已从本机配置或仓库提示中读取到的验证命令与设置。
- `needs_answers`：尚缺的必填项清单（按固定顺序最多 4 问：单仓/多仓、无 CI 仓是否开启 `allow_no_ci`、是否允许代合主干 `allow_mainline_merge`、本地验证命令）。
- `confirm_argv`：`needs_answers` 为空时给出的可直接执行的确认命令参数列表。

只回答 `needs_answers` 里列出的问题，带答案再预览一次确认无误后执行 `confirm_argv`（或在终端直接交互运行 `loop init`）。

首次非交互确认时，省略 `--allow-mainline-merge=yes|no` 默认关闭。交互时还可选合并方式，回车保留原值。执行预览返回的参数时请保留等号，包括空命令 `--verify-cmd=`。

### 2. 重入幂等与队友仓库自动沿用

- **重复执行安全**：对已登记仓库再次运行 `loop init --dry-run --json`，未传入的选项不会覆盖既有的 `allow_no_ci`、`allow_mainline_merge`、`merge_method` 或验证命令；没有任何变更时 `registration.noop` 为 `true`。
- **队友已接入的仓库**：如果仓库里已有团队提交的 `.xxn-loop/hints.md` 验证命令块，本机首次接入会自动识别为待补登记并沿用该验证命令，无需重复输入。

### 3. 多仓绑定

- **首次以多仓接入**：在主仓预览 `loop init --dry-run --json --mode multi --extra-repo <owner/repo>`，确认后执行。
- **后续追加附加仓**：在主仓直接运行 `loop init --dry-run --json --extra-repo <owner/repo>`，无需显式再传 `--mode multi`，主仓原有配置和既有附加仓都会完整保留（注意：显式传 `--mode single` 同时传 `--extra-repo` 会被拒绝且零写入）。
- **绑定附加仓本地路径**：切到附加仓本地克隆目录运行 `loop help`，会识别出本地路径待更新；按提示运行 `loop init --dry-run --json` 确认一次即可补绑 `local_path`，仓库顺序和主仓地位不变。

## Day-N：日常推进、`loop help` 与 `xxn-lite-loop-help`

### 1. 用 `loop help` 看当前状态与 `下一步：`

日常在任意仓库中忘记状态或不确定怎么推进时，运行只读向导：

```bash
loop help
loop help --json
```

`loop help` 一次只读调用聚合本机体检、仓库登记和需求台账，输出统一状态字段（`onboarding_state`、`work_state`、`entry_mode`、`pending_setup`、`update_summary`）与结构化 `next_steps`。

- 人读文本会在顶部显示当前状态与空状态或待办摘要，在发现新版本或技能版本漂移时给出轻提醒，并在末尾给出最多一个以 `下一步：` 开头的动作块；凡是会写盘的命令都会在同一行标注“会写入”。
- `update_summary` 全程只读、零网络、零写入：只读取已存在的 `<loop_home>/update-check.json` 缓存并比对已装技能版本与当前命令行版本。
- 认证或网络失败时，命令按实返回非零退出码并在错误后给出 `下一步：` 排查提示，不伪装成冷启动。
- **JSON 兼容性契约**：`loop help --json` 保持 `schema_version=1`，后续演进采用纯增字段契约，**所有消费方必须忽略未知字段**。

### 2. 随包只读向导 `xxn-lite-loop-help` 与复盘技能 `xxn-lite-loop-retro`

`loop-install`（以及离线安装脚本）会默认注册主技能 `xxn-lite-loop` 及两个原生技能 `xxn-lite-loop-help`、`xxn-lite-loop-retro`（如需同时注册全部 25 个随包辅助技能，可在安装时加 `--with-helper-skills` / `-WithHelperSkills`）。

- `xxn-lite-loop-help` 全程只读、零写入，用来把 `loop help --json` 的结果翻译成业务大白话，并给出可直接复制发给搭档的话术。
- `xxn-lite-loop-retro` 只读汇总已结束需求的指标和便签，给出跨需求复盘建议。用 `loop help --skill xxn-lite-loop-retro --json` 查看步骤和确认边界。
- 规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。随包文件的硬协议属于第一层，不能覆盖。已装本地完整工程方法论或辅助技能时，默认内环实践自动让位，无需重复执行。
- 用 `loop help --method delivery --bundle` 查看通用与交付方法论，随后是仓库和个人提示词。旧 `<loop_home>/methods/` 文件保留但不再加载。`loop doctor` 和 `loop config check` 会提醒迁移，可把提醒写进 `hints.md`。
- 用 `loop help --skills` 查看 27 项技能（25 项 MIT 改编技能和 2 项原生技能）。用 `loop help --skill xxn-lite-loop-help --json` 查看当前生效文件的绝对路径（`<loop_home>/skills/` 存在同名个人覆盖时优先）。

### 3. 日常速查与流程档位

```bash
# 查看生效的分层配置与校验结果
loop config show
loop config check

# 查看当前账号负责的活跃需求与下一步受控动作（纯只读 JSON）
loop status --json
loop next --json

# 导出团队级工程偏好模板
loop config template --scope repo

# 查看设计模板并离线校验设计文档
loop template design
loop design-check --file <路径>

# 交付/修复会话在干活分支推送后受控开 PR 或幂等复用（自动推导仓、源分支与基线分支）
loop pr create --brief <简报key> --title <标题> --json
```

在已就绪仓库中提出需求时，按复杂度选择三档之一：

- **直行**：范围清楚、风险可控的改动。
- **定型**：适合多阶段设计或跨仓协作。默认在需求设计（含测试期望）、进入环境验证、合并主分支时确认，关闭复盘，评审上限 2 轮。
- **实证**：关键架构改动或高不确定性任务，强调实跑验证证据与独立审查。

### 4. 版本检查、发布说明与原地升级

```bash
# 查看当前命令行版本
loop --version

# 联网检查最新版本，并检测技能目录与命令行版本是否一致
loop-install --check

# 查看发布说明（断网或传 --offline 时自动读取随包 CHANGELOG.md）
loop-install --changelog
loop-install --changelog --offline

# 先预览再执行原地升级与技能同步
loop-install --upgrade --dry-run
loop-install --upgrade
```

- 设置 `XXN_LOOP_NO_UPDATE_CHECK=1` 可关闭 `loop-install --check` 与 `loop-install --changelog` 的联网检查。
- 如果只需把某个技能目录同步到当前命令行版本，可先运行 `loop-install --dry-run --target <目录>` 预览，确认后执行 `loop-install --target <目录>`。

启动协议、规则优先级与五条不可关闭底线见 [SKILL.md](../SKILL.md)；版本变更记录见 [CHANGELOG.md](../CHANGELOG.md)；GitHub / GitLab 适配器说明见 [docs/forge-adapters.md](forge-adapters.md)；`loop status --json` 快照契约见 [docs/status-json-schema.md](status-json-schema.md)。
