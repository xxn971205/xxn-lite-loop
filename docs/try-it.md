# 上手指南：Day-0 / Day-1 / Day-N

本指南按实际使用阶段分为三部分：Day-0 本机安装与初始化、Day-1 仓库首次接入与多仓绑定、Day-N 日常推进与只读向导。全程支持零个人配置开箱使用。

四图上手指南 · [01 角色分工与技能选择](images/guide-01-overview.png) · [02 从安装到第一单上线](images/guide-02-onboarding.png) · [03 配置菜单与对话示例](images/guide-03-config.png) · [04 成长路线与常用指令](images/guide-04-roadmap.png)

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

**离线或受限网络兜底**（完全离线需预先准备 Python `>=3.11`，使用实际的 wheel 文件名）：

- **仅有本地 `.whl` 文件（免源码目录，无需构建依赖，macOS / Linux / Windows 通用）**：直接安装 wheel 后运行 `loop-install` 注册随包技能：

```bash
uv tool install --force --reinstall ./xxn_lite_loop-4.5.0-py3-none-any.whl
loop-install --dry-run
loop-install
```

- **完整本地源码目录（含 `SKILL.md` 与 `src/xxn_lite_loop/skills/`）**：进入已获取的源码目录后运行离线脚本。若处于完全离线且 `uv` 缓存不含构建依赖 `hatchling` 的环境，必须额外传入 `--wheel <本地.whl路径>`（Windows 为 `-Wheel <本地.whl路径>`），或提前预备包含 `hatchling` 的 `uv` 缓存：

```bash
# macOS / Linux（在本地源码目录内执行；离线且无 hatchling 缓存时追加 --wheel ./xxn_lite_loop-4.5.0-py3-none-any.whl）
bash install.sh --dry-run
bash install.sh
```

```powershell
# Windows（PowerShell，在本地源码目录内执行；离线且无 hatchling 缓存时追加 -Wheel .\xxn_lite_loop-4.5.0-py3-none-any.whl）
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
  - `PreToolUse` 客户端按退出码决定是否执行时，优先用 `--protocol exit-code`。退出码 `0` 放行，`2` 拦截并把原因写入 stderr，两者 stdout 都为空。下例也可用 `auto` 识别。
    `{"hook_event_name":"PreToolUse","tool_name":"bash","cwd":"/path/to/session","tool_input":{"command":"git status","workdir":"/path/to/managed/dir"}}`
  - 只看退出码的客户端**不要用 `--protocol decision-json`**。该协议拒绝时仍返回 `0`，在 stdout 的顶层 JSON 中给出 `"decision":"deny"`。误配会让正常拦截和异常拒绝（fail-closed）都被静默放行。
  - 仅当客户端要求退出码 `0` 且通过标准输出决策 JSON（`{"decision":"allow"}` / `{"decision":"deny","reason":"..."}`）判定拦截时，挂 `--protocol decision-json`；含外仓 `workspacePaths` 零 Python 快路径示例：`{"hookEventName": "pre_tool_use", "workspacePaths": ["/path/to/outside-repo"], "toolCall": {"name": "shell", "args": {"CommandLine": "git status", "Cwd": "/path/to/outside-repo"}}}`；
  - Windows PowerShell 挂钩请使用 `-NoProfile -ExecutionPolicy Bypass -File <loop-guard.ps1路径> --protocol <exit-code|decision-json>`，不要使用 `-Command` 拼接；
  - 守门超时预算可通过 `XXN_LOOP_GUARD_TIMEOUT_SECONDS` 调整（默认 `8` 秒）：内部截止时间先触发并拒绝；外层超时会强杀进程树，Loop 目录内或有显式会话根时拒绝，外仓放行。
- **缺失 `loop` 时的降级兜底与挂载建议**：当非交互终端找不到可执行 `loop` 或其异常退出时，薄壳守门会先检查是否携带 `--session-root` / `XXN_LOOP_SESSION_ROOT` 或当前物理工作目录是否落入 Loop 根目录（默认 `~/.xxn-loop`）：在 Loop 根目录内或携带显式会话根时继续按协议 fail-closed（`exit-code` 返回退出码 `2`，`decision-json` 返回拒绝决策 JSON）；确认位于 Loop 根目录外仓时则按协议放行（`exit-code` 静默退出码 `0`，`decision-json` 返回 `{"decision":"allow"}`），不会误伤普通外仓。为确保正常路径始终走完整 C8 作用域解析，启用全局挂载前仍建议确认非交互终端可直接执行 `loop --version`（或按需挂载到对应工作区配置）。
- **定位说明**：守门脚本的目标是防止协作会话在日常执行中跑偏（如误推受保护分支、越权直连写平台接口或偏离角色目录），并非替代操作系统沙箱隔离恶意对手。
- **工作区认领与已登记主检出的残余风险边界**：已登记主检出（要求显式配置 `_repos_source == "explicit"` 并命中 `repos` 或 `local_path`，按静态「命令 + 参数 → 角色」表放行管理命令且保持 `user_authorized=False`）与 worktree 认领边界所解决的是「单元会话在自己的 linked worktree 里被当成外部终端」（以及把未登记外仓误当已登记主检出）；该机制并非操作系统沙箱，**不宣称可彻底阻断所有目录切换**——若会话手动 `cd` 切回已登记主检出目录，其残余风险由**远端分支保护**、**精确 head SHA 原子合并校验**以及**用户确认记录（`confirm` / `plan_sha256` 审批单）**共同兜底。

#### 命令行客户端挂载示例（可选）

如果客户端支持 `PreToolUse`、通过标准输入传入 JSON，并按退出码决定是否执行命令，可按下例挂载。先运行 `loop guard --print-hook-paths`，用返回的绝对路径替换示例路径。按系统选一份，将配置合并到客户端配置目录下的 `hooks.json` 或 `settings.json`。文件名和字段以客户端支持的格式为准。

- 如果客户端不直接读取这两个文件，先安装并启用 Hook 桥接插件，在插件中指定实际的配置文件路径。
- 按客户端上报的工具名设置 `matcher`，大小写不匹配会导致 Hook 一次也不触发。工具名为小写且支持正则时可用 `bash|pwsh`。要匹配全部工具，按客户端约定留空或用通配符 `*`。
- 选择能完整透传 `tool_input` 的桥接模式，保留 `command`、实际命令目录（`workdir` 或 `cwd`）和附加字段。如果插件只传命令文本，从外仓调用时守门可能看不到目标工作树。此时直接在认领工作树内启动角色会话，并在该目录执行命令。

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

#### 验证客户端确实拦截

在已认领的交付或修复工作树中，让客户端通过已挂钩的命令工具依次执行以下两条命令。第二条只对本地仓库 `.` 做预演，即使漏拦也不会更新引用。

1. `git status` 应正常执行。
2. `git push --dry-run --force . HEAD:refs/heads/loopwork/guard-check` 应在 Git 执行前被拒绝。检查 Hook 日志，确认退出码为 `2`，stderr 有 `GUARD BLOCKED` 和强推原因。

若看到了 Git 的预演结果，守门没有生效。没有 Hook 日志时检查插件、配置路径和 `matcher`。有日志却放行时核对协议和实际传入的目录。直接调用守门脚本只能验证脚本本身。

### 3. 个人偏好：零配置启用或按模板选配

- **零配置启用（推荐）**：无需创建个人偏好文件，直接进入 Day-1。
- **按裁决改计划**。用户在“待您裁决”选改计划或回需求规划后，运行 `loop record plan --issue <仓#号> --file plan.md --refs <本地提问键>`。从等待提示复制完整的 `ask:待您裁决:…`，不要填 `confirm:…` 或混入未答提问。回需求规划还要在 `redo` 中包含 "2" 和 "4"，并在 `stages` 中把 "2" 排在 "4" 前。关联不符时返回 1，未写入，可修正再交。
- **改设计后复验**。在“改设计”提问中选择回需求规划时，用 `--refs` 引用对应的 `ask:改设计:…`，同样重开 2 和 4。新路线生效后不再重复分诊该问题，其他待修问题仍要处理。设计或测试期望变更后，重新确认并逐项实跑通过才能正常完成关单。
- **返工接手**。先读简报第 4 节的来源键和前次反例。遇到连续失败先核对共同前提。摘录中的 `loop_cmd` 是历史命令展示，重放简报仍返回原文。
- **手动接力**。客户端不支持自动跨窗口编排时，让调度给出下一份简报。交付或修复时，从简报指定的需求基线创建对应干活分支和独立工作树，在该目录打开新窗口，原样粘贴简报，让新会话先认领再执行。轻量单元按简报在新会话认领，无需建工作树。回执落账后，把门铃消息转给调度，由调度核对台账并安排下一步。
- **模型标识**。个人 `preferences.yaml` 的 `models.*` 留空（`null`）沿用默认。要指定模型，只填当前客户端支持的模型标识，不要跨客户端照搬。
- **按模板选配**：运行 `loop config template --scope personal` 获取与 `config_schema.py` 同源的带注释模板（`models` 包含 `stage`、`intake`、`planning`、`delivery`、`verification`、`release`、`fix`、`ruling`、`follow`、`retro`、`patrol`、`scheduler` 共 12 个外环槽位，另有 1 个可选内环槽位 `subagent`：`stage` 为 5 个子阶段兜底、非阶段 6 角色严格零回退；每槽留 `null` 沿用默认，也可填单字符串或非空有序候选池，候选项兼容纯字符串与 `{model, use}` 对象），备份已有文件后再将你明确要改的项写入 `<loop_home>/preferences.yaml`，写完运行 `loop config check --json` 校验通过即可。`subagent` 的具体候选仅在本机配置和承接、规划、交付、修复的 `--bundle` 中可见。外环调度与唤醒会向消费端透传首选 `model` 及候选池 `model_candidates`，内置默认规则为：带 `use` 用途说明且与当前卡点/阶段/任务明显匹配时优先选用，否则按列表顺位首选，不可用或额度耗尽按池内剩余顺位降级，严禁越权调用池外模型，全池不可用则停止启动并告知搭档/用户。

要限制并发，在个人 `preferences.yaml` 中合并以下设置。工程偏好不能设置 `models` 或 `concurrency`。

```yaml
concurrency:
  max_mainline_sessions: 4
  max_group_mainline_sessions: 2
  max_follow_sessions: 1
```

上例允许全机同时运行 4 个主线会话，每个工程组或未分组单仓至多 2 个。共享仓同时受所属各组限制。跟进单独计数，全机最多 1 个。各项用正整数或 `null`（不限），同时设置时组上限不能大于全机主线上限。满额时等待名额，不用反复启动。启用限额且 `incomplete_repos` 非空时，先排查查询失败的仓库，调度暂停开新会话。

## Day-1：仓库首次接入、重入幂等与多仓绑定

### 1. 先预览，再只回答必须回答的问题

进入已配置 `origin` 远端的 Git 仓库（支持 GitHub 与 GitLab），先运行只读预览：

```bash
loop init --dry-run --json
```

人读查看也可以运行 `loop init --dry-run`。该命令不落盘，会扫描 `origin`、默认分支、CI 文件以及仓库内已有的 `.xxn-loop/hints.md`，并在 JSON 中返回：

- `registration`：当前登记状态（`unregistered` / `unbound` / `registered`）、仓库清单变化与 `noop` 标志。
- `known`：已从本机配置或仓库提示中读取到的验证命令与设置。
- `needs_answers`：尚缺的必填项清单（最多 5 问，依次为跨平台或跨主机的登录账号 `owner`、单仓或多仓 `mode`、无 CI 仓是否放行 `allow_no_ci`、是否允许代合主干 `allow_mainline_merge`、本地验证命令 `verify_cmd`）。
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

### 4. 同时管理多个平台和工程组

接入预览可能只读查询目标账号和 CI。若跨平台或跨主机时未探测到账号，在附加仓运行 `loop init --dry-run --json --owner=lin-dev` 再核对。`owner` 是该平台的登录名，可以与仓库路径里的组织名不同。同平台同主机才可沿用顶层账号。跨平台或跨主机缺少 `repos_config.<repo>.owner` 会阻止写入。在 `loop doctor --json` 的 `repo_owners` 核对。

运行 `loop config template --scope json` 查看模板。以下示例让 GitHub 的服务仓同时参加两个组，GitLab 的客户端仓只参加 `shop`。先备份已有配置，把示例中的账号、站点、仓库和 `local_path` 换成实际值，再合入 `<loop_home>/.loop-config.json`。若指定了全局 `--config` 或 `LOOP_CONFIG`，修改对应文件。

```json
{
  "forge": "github",
  "host": "github.com",
  "owner": "lin",
  "outbound_redact": "public",
  "repos": ["acme/api", "shop/mobile"],
  "groups": {"shop": ["acme/api", "shop/mobile"], "services": ["acme/api"]},
  "repos_config": {
    "acme/api": {
      "local_path": "/work/api",
      "required_ci": [],
      "allow_no_ci": false,
      "allow_mainline_merge": false,
      "default_track": "stable",
      "tracks": {
        "stable": {"base": "main", "test": "qa", "default_test": "qa", "release": "main"},
        "release": {
          "base": ["release/*"], "default_base": "release/v1",
          "test": ["qa/v?"], "default_test": "qa/v1",
          "release": ["publish/*"], "default_release": "publish/v1"
        }
      }
    },
    "shop/mobile": {
      "forge": "gitlab",
      "host": "gitlab.example.com",
      "owner": "lin-dev",
      "outbound_redact": "internal",
      "allow_offline": true,
      "local_path": "/work/mobile",
      "tracks": {"stable": {"base": "main", "test": "integration", "default_test": "integration"}}
    }
  }
}
```

如果 `shop/mobile` 只能在内网访问，可像上例一样设置 `repos_config.<repo>.allow_offline`。只接受布尔值，默认 `false`。在线时该仓照常巡检、占用并发名额。

断开内网后运行 `loop status --json`。此时仍能看到 `acme/api` 的需求，`offline_skipped_repos` 列出 `shop/mobile`，不影响其他仓开会话或空闲时巡检退场。若保留默认值，该仓会列入 `incomplete_repos`。运行 `loop status --group shop --json` 显式选中离线仓时仍会报错。全仓都断网且有任一仓未允许离线时，查询返回退出码 `3`。

`groups` 的组名非空且忽略大小写唯一，每组至少列一个已登记仓库。单仓使用时只保留 `acme/api` 的登记和配置，删掉组内其他仓或直接省略 `groups`。运行 `loop config check --json` 校验，再用 `loop config show` 核对生效值。`required_ci` 按仓填写必需检查。只有分支无保护、无必需检查且确无检查结果时才能用 `allow_no_ci: true`。`merge_method` 可按仓锁定合并方式，命令行不能覆盖，GitLab 不支持 rebase。

### 5. 给这次需求选分支

先用 `loop template plan` 取完整路线模板。将以下片段放入路线文件的顶层，单仓时只保留该仓。示例让服务从 `release/v1` 开发、送 `qa/v1` 联调、发到 `publish/v1`。客户端走自己的稳定轨道。

```yaml
repo_tracks:
  acme/api:
    track: release
    base_branch: release/v1
    test_branch: qa/v1
    release_branch: publish/v1
  shop/mobile:
    track: stable
    base_branch: main
    test_branch: integration
    release_branch: main
```

- `tracks` 的轨道名非空且忽略大小写唯一。单轨自动选定。多轨可用 `default_track` 指定已声明的默认轨道，否则路线必填 `track`。未配置轨道的仓省略绑定，沿用平台默认分支起步和发布，不合测试分支。
- `base` 必填，`test` 可选，`release` 省略时沿用 `base` 规则。写一个分支名或非空规则列表。`*` 匹配零个或多个字符，`?` 匹配一个字符，均不跨 `/`。禁止 `**`、`[]` 和首段能匹配 `loop` 或 `loopwork` 的规则。
- `default_base`、`default_test`、`default_release` 必须是符合对应规则的确定分支。单个精确 `base` 可以推断起点，否则没有默认值就要填 `base_branch`。远端起点须存在，基线切出或交付、修复简报发出后不得改起点。
- `test` 只规定允许哪些分支。`test_branch` 省略取 `default_test`，无默认或显式 `null` 就跳过联调。`release_branch` 省略取 `default_release`，再回退到起点，结果仍须符合发布规则。测试分支不能与起点或发布分支同名。

### 6. 配置外发敏感词

要让内部项目代号只在对外发布时被拦截，把它写进个人 `<loop_home>/redact.yaml` 的 `public_only`。通用隐私词放在顶层。仓库专用规则可单独写在 `<repo>/.xxn-loop/redact.yaml`，格式相同。不要把真实敏感词提交到公开仓库。

```yaml
v: 1
terms: [PRIVATE_ALIAS]
public_only:
  terms: [PROJECT_ORCHID]
  domains: [intra.example.com]
```

两层都接受词条 `terms`、人员 `people`、域名 `domains`、正则 `regex` 列表和替换映射 `replacements`。日常写入命中映射的原键也会被拦截，需自行改写。未配置词典时不拦敏感词，仍检查本机路径。

`.loop-config.json` 按目标仓选策略。`repos_config.<repo>.outbound_redact` 优先于顶层 `outbound_redact`，不根据平台可见性自动切换。要让仓库沿用顶层设置，省略该仓的 `outbound_redact`。

| 策略 | 日常写入检查哪些规则 | 只配上面的个人词典时 |
| --- | --- | --- |
| `public`（默认） | 个人、目标仓和已知且本地已检出的参与仓，含顶层与 `public_only` | `acme/api` 拦截两个词及内网域名和子域名 |
| `internal` | 个人与目标仓的顶层 | `shop/mobile` 拦截 `PRIVATE_ALIAS`，允许 `PROJECT_ORCHID` |
| `repo_only` | 仅目标仓顶层 | 个人词典不参与匹配，通用隐私词也需写在仓库词典里 |

独立工作树与主检出的仓库词典取并集。复盘出仓始终检查个人和来源仓的两层规则。日常写入允许的内部代号，复盘时仍需脱敏。

1. 运行 `loop config check --json`，看 `outbound_redact.default` 和 `outbound_redact.repos`。若策略不符，用 `loop doctor --json` 查看 `checks` 中的 `outbound_redact` 和 `drift_warnings`。优先用全局 `--config`，其次是 `LOOP_CONFIG`。真实平台默认先找 `<loop_home>/.loop-config.json`，缺失再找当前目录同名文件。显式 `--forge fake` 默认只找当前目录。
2. 若 `config_errors` 报词典错误，先修复对应文件。即使某层不参与匹配，也要通过校验。空文件、缺少整数 `v: 1`、重复键、未知字段（含 `allowlist` 和 `exclude`）、悬空链接、非法或能匹配空串的正则都会阻止写入。
3. 若日常输入提示“外发敏感词拦截”，Stage A 返回 `rc=1`，远端零写入，本地写日志未追加。按目标仓、字段和行号定位，再按词典来源和规则序号查原词。例如 `public_only.terms#1` 表示该列表第一项。报错只给匹配长度，不回显原词或原正则。改写后重试，回执先跑 `loop template receipt --validate --brief <简报key> --file <回执.md>`。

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
- 用 `loop help --method delivery --bundle` 查看随包的通用与交付方法论。随后依次加载团队 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md`、个人全局 `<loop_home>/hints.md`。缺文件会跳过，提示正文不写进共享简报。
- 只想在本机对这个仓库加提醒时，先在主检出的 `.git/info/exclude` 里单独加一行 `/.xxn-loop/hints.local.md`，再创建该文件。到独立工作树运行 `loop config check --json`，查看 `hints_summary.repo_local.path` 是否指向刚建的文件。
- 工作树缺少的文件会逐个回退到主检出读取。即使 Git 忽略了整个 `.xxn-loop/`，工作树已有的 `hints.md` 仍可搭配主检出的 `preferences.yaml`。用 `loop config show --json` 查看 `sources.repo_yaml.path`。日常外发和复盘脱敏都对两边的 `redact.yaml` 取并集，任一侧文件损坏或链接悬空都会阻止外发。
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

在已就绪仓库中提出改动时，先判断是否命中**免走 Loop（搭档直改）**边界（单仓、零高危面、不改核心业务规则/对外契约/数据模型、体量一眼看完且零歧义，如纯文档/方法论/提示词/文案/错别字/版本号发版/显而易见单点小修）；命中时可免建单、不唤调度巡检，但仍走独立分支/工作树 → 本地快检 + 至少一次轻复核 → 单个普通 PR 进主干过 CI 按精确提交合入（不裸推主干）。同中「免走 Loop」与「直行」一律归「直行」；直改中途范围扩大、触高危面或用户要求留账时立刻停手转入标准 Loop 按三档判据建单。其余需求按复杂度选择三档之一：

- **直行**：范围清楚、风险可控的改动。
- **定型**：适合多阶段设计或跨仓协作。默认在需求设计（含测试期望）、进入环境验证、合并主分支时确认，关闭复盘，评审上限 2 轮。
- **实证**：关键架构改动或高不确定性任务，强调实跑验证证据与独立审查。

例如验收桌面安装包，在测试期望的「在哪测」列写清系统、谁负责构建、允许的实机操作和费用上限，注明已有证据和待补项。派发阶段 4 前，调度优先用项目脚本核对构建来源、版本、所需签名和检查记录。即使版本号相同，旧提交的安装包也要先换成当前需求基线的包，再复核独立审查证据。

例如首次验收有三项，列表显示失败，详情通过，导出没跑。修复后默认增量复验。若只改列表展示，重跑列表和导出，在回执里引用详情通过时的基线和实跑记录，说明详情为何不受影响。若列表和详情共用的组件也改了，详情也要重跑。涉及核心链路、影响不清或明确要求全量时，全部重跑。

交付合入后，即使没写 `redo` 也要按新基线核对，旧上线准备和合并确认不能沿用。只重开 4 可以核对原证据。只重开 5 且无新合入，无须复验。阶段 4 的计划项可填 `full_retest: true`，只影响新简报，已完成时须同时把 `"4"` 列入 `redo`。

#### 在工作台核对复验范围

1. 打开**需求详情 → 进展**。在**拟定下一步**展开**重新规划**，粘贴下一版计划原文，点**预估复验**。例如，原有两项实测通过，追加 3.2 但尚未合入，最多重跑两项。实际必验数要等合入后才能确定。
2. 合入后刷新工作台。点**推进路线**中对应的交付记录查看影响，或点阶段 4 的**查看依据**。在**验收与合并**展开测试编号，核对原因、仓库、原基线和本轮基线。点回执键跳到本单评论和检查。用**返回进展**回到原处。
3. 分开看判定和执行结果。**可复用**表示有资格沿用，验收人核对并交回后才显示**已复用**。**缺证**标出缺少原实测的项，不另加次数。**授权豁免**只针对标明的尝试。只修夹具时可能业务必验为零，仍需跑单列的改动检查。

草稿只留在当前窗口。修改输入、切换需求或刷新后需重新试算。遇到**未知**先按提示补证，连接失败或身份变化时先刷新核对。旧引擎不支持核算时仍可查看原有记录、正文和草稿。

如果删除了阶段 4，且 3.2 实测交回后又合入了 3.1 的改动，即使最后才合入 3.2，预览仍会列出缺口。阶段 4 在 3.2 简报签发后重开或交回有效回执，也要重新核对。请恢复阶段 4，或等其余交付合入、修复和问题处理完毕后，重开 3.2，按新简报逐项实测并合入。

```sh
loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json
loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json --plan-stdin
```

用登记主仓及单号替换示例。可加 `--identity` 限定读取来源，已结束单加 `--include-ended`。候选用下一版计划原文（Markdown 前置字段或 JSON，引用写进 `refs`）。试算只读，不保存、不授权。实际修改仍由搭档提交。

- `current` 显示本轮清单和 `execution`，`estimate` 显示候选版本、重开与待合入单元。`state` 为 `effective`、`waiting` 或 `invalid`，后两者查 `reasons`。身份变化、缺设计或合入见证不全时先刷新或补证。
- `items` 逐项列明原因、相关合入、原实跑回执 `source`、原基线和当前基线。`counts.required` 为实际必验数，待合入时为 `null`，看 `minimum` 到 `maximum` 的范围。缺证与必验可重叠。单元放行看 `authorizations`，不能当作单项通过。
- 仅测试、文档、构建可声明如 `无业务影响|测试|只修夹具路径，入口、断言和产物不变|运行夹具测试并核对输出`。即使业务必验为零，也须按 `change_checks` 逐笔填写如 `CHANGE-1` 的 `实跑|本轮基线|核实依据、命令和结果`。失败报有问题。若影响断言、依赖或产物则列受影响项，独立核对发现遗漏时扩验，范围不明全验。多仓基线按简报顺序照填。

按简报保留原有 C 项，在 `checks` 中追加简报列出的检查项。已有验收历史的普通交付和标准修复按简报用 `impact` 声明直接和间接受影响的编号，例如 `TE-1|只改列表排序`，多项用英文逗号分隔。需要全量时填 `核心|理由`、`不明|理由` 或 `全量|理由`。验收者对照变更独立核实，下面是复验回执的三个追加项。

```yaml
  - {id: TE-1, ok: true, evidence: "实跑|rev2|打开列表，顺序正确"}
  - {id: TE-2, ok: true, evidence: "复用|receipt:4#1|详情读取路径未变，原基线 rev1"}
  - {id: TE-3, ok: true, evidence: "实跑|rev2|导出后核对行数一致"}
```

上例用 `rev2` 代指简报指定的基线。实跑和扩验先核对实际测试版本，填写完整合入提交号，多仓时按简报填写全部仓库及提交号。平台和本地合并记录都缺少合入提交号时，先核实并补齐合并记录，再开验收简报。复用时照填简报给出的来源。若发现详情也用了改动的组件，将该项改填 `扩验|共用排序组件|rev2|打开详情，顺序正确`。失败或未跑的项填 `ok: false` 并说明原因，按“有问题”交回。旧简报沿用原判定，缺少逐项证据时下一轮全量。

#### 桌面工具与帮助

运行 `loop desktop capabilities --schema desktop.v1 --json`，或用 `loop desktop capabilities --help` 查看用法。目录只读，独立于 `loop status --json` 的 `status.v1` 快照。

- `engine_version` 和 `schema` 标识引擎与协议。`protocol` 列出子动词、后果和可用性。当前开放 `capabilities`、`repos`、`observe`、`issue-read`、`verification-preview`、`config-read`、`config-preview`、`config-apply`、`init-preview`、`retro-inventory`、`retro-reports` 和 `retro-report`。守门按子动词检查，非搭档工作会话尝试 `config-apply` 或使用未知动词会被拦截。
- 在**工具与帮助**搜索“合并”。`tools` 中的 `example_effect` 描述复制后运行示例的结果。例如 `loop merge --help` 只显示帮助。真正合并前看 `operation_effects`、`authorization`、`directory` 和 `recovery`。主检出角色表 `main_checkout_roles` 不代替用户授权。工具页不会替你执行命令。
- 打开**生效配置全文**，展开字段查看 `fields` 的内置默认值、可设置层和限制。实际生效值用 `loop config show` 核实。搜索 `loop ask` 或 `loop problem` 可查看 `retired` 中的替代方式。
- 旧版或未知协议仍可显示已核实的状态，未核实的入口只提供参考用法。配置保存不可用。窗口草稿不落盘。

#### 查看工程与历史

运行 `loop desktop repos --schema desktop.v1 --json`。在工作台选择工程组或单仓，点击圆环、待办和工程分布核对同一批需求。参与工程只影响名额，需求按主仓与编号计一次。待办包含在未结束需求中。未开工只含已规划和待规划。

在**运行与巡检**查看同一轮结果。命令行运行 `loop desktop observe --schema desktop.v1 --json`，需要历史时加 `--include-ended`。查询不执行巡检、不刷新宿主、不写 HTTP 缓存和预筛冷却文件。

- **会话**按台账未停记录列出。点需求看本次宿主状态，点角色看当前配置候选。宿主快照默认超过 300 秒或超前超过 60 秒时，运行状态未知。30 秒停会核验窗口仅供核对，实际停会仍由引擎判断。
- **调度与排队**看 `observation.main`、`follow`、`group_used` 和 `occupied`。同一需求、单元和尝试在全机只占一次，主线在每个参与组各占一次，跟进走独立池。仅宿主在跑且能关联需求的会话计入占用。无法归属的观测只列数量。看 `status.issues[].pending_actions` 中的开会话候选和 `waiting` 中的排队原因，两者都尚未占用。
- **巡检与对账**看 `status.summary.patrol_needed` 和 `idle`。调度空闲时仍可能有待答事项。点击待我处理核对。

- `repos` 包含登记列表和单仓配置中出现的全部工程。`binding` 核对主检出和远端。`setup` 为初始化状态。指定自定义登记文件或无法核实目录时，就绪状态可能未知。
- `coverage` 为 `complete` 才能确认查全。`offline` 表示允许离线而跳过，`denied` 表示授权不足，`incomplete` 表示未查全。`missing_owner` 需单独配置该站点的负责人，`slug_collision` 需核对同名工程的站点和登记。命令成功也可能有缺口。
- `status` 是同轮的 `status.v1`。默认只读未结束需求。点击**读取历史**或加 `--include-ended` 再查已结束需求。刷新后，**上次以来**只比较同一窗口、身份与历史模式下两轮均查全的工程。未再查到的需求仍需核实。

在**工程管理**点击**接入工程**，选择本地主检出。也可进入该目录运行 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json`。检查 `binding`、`needs_answers`、`doctor_ok` 与 `diagnostics`。预览可能查询站点账号和流水线，`wrote_files` 为空。确认接入仍需运行 `loop init`。

#### 读需求正文和待办

1. 按 ⌘ K 或 Ctrl + K，输入主仓和编号，例如 `team/app #12 设计`。输入至少两个字可按需检索当前范围的正文。点击**取消检索**停止。无权读取和未查全的需求不计入已检索数。
2. 在**需求池**选择**连读设计**，或打开详情中的**需求设计**或**需求原文**。切换**原文**可核对原句。按 Esc 逐层返回。
3. 在**待我处理**核对提问、选项与目标提交。先处理主干冲突。刷新后提问或目标变化时旧草稿失效。新需求需指定主仓。草稿只在本窗口保留，不会建单、答复或合并。

命令行运行 `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json`，将示例换成登记主仓和单号。已结束需求加 `--include-ended`。加 `--identity` 和上次 `observe` 的身份摘要可限定读取来源。加 `--version 1` 可核对指定设计版本，省略时读当前版。

- 先看 `state`。`ready` 表示已读到记录。`changed` 需刷新来源，`denied` 表示无权读取或不在范围，`missing` 表示未找到，`unavailable` 表示暂不可用。
- 无设计记录时 `design` 为空，初始正文见 `request_text`。只有正文、设计与测试三个摘要都匹配时才返回 `design.text`。版本不可用、正文缺失或不符分别标为 `unavailable`、`missing`、`different`。无法还原已被覆盖的原文。
- `timeline` 列出有效评论及验收依据。`asks` 是待答提问，`targets` 是当前合并目标，`conflict_repo` 标识冲突仓库。轻量查询 `observe` 在 `decisions` 中按主仓和单号附提问与目标信息，不返回整篇设计。

#### 核对复盘与改进凭据

1. 在**复盘中心**点**读取历史**。按工程核对新增、低号补结、首次和仍在途的保留项。也可运行 `loop desktop retro-inventory --schema desktop.v1 --json`。在 `inventory` 中，`newly_ended`、`late_closed`、`first_inventory` 分别列出三类候选编号。`null` 表示未知。覆盖不全或上次保留的编号本轮未查到时，`suggested_watermark` 为空。未查到的编号见 `unobserved_pending`。单项复盘回执见 `reviews`，在**交付记录**打开证据核对原文。
2. 打开**摩擦记录**或全局搜索，核对关联需求与原记录。未绑定记录和整份便签原文仅在**全部工程**查看。记录摩擦、拟转单与起草改进只保留在本窗口。浏览不写入便签或水位。
3. 运行 `loop desktop retro-reports --schema desktop.v1 --json` 获取本机报告索引。加 `--include-content` 读取便签、报告原文与改进凭据。只读一份时，复制索引的完整 `plan_sha256`，运行 `loop desktop retro-report --plan-sha256 <摘要> --schema desktop.v1 --json`。两条命令都可加 `--identity` 和上次查询的身份摘要。身份变化时刷新，版本不匹配时不返回原文。不要外发这些内容。

工作台只读当前 `<loop_home>/state/` 下本人留存的普通文件，不接受自选路径。报告名匹配 `retro*report*.json` 或 `retro*report*.md`，内容须为可校验的 `retro:v1`，至少一条来源关联已登记工程。跨仓报告保留全部来源。用以下文件核对**改进跟踪**，它们都需匹配 `plan_id`、引擎计算的 `plan_sha256` 和条目 ID。

- `retro-approval*.json` 为审批单。只看 `items[].approved=true` 的条目。
- `retro-result*.json` 为本人留存的 `loop retro apply --plan <计划> --approval <审批单> --json` 成功输出。预演不计。按 `results[].id` 核对实际去向、执行方式和结果。已转单或已成包时，效果仍待验证。
- `retro-evidence*.json` 每份记录一个条目。保留真实交付或独立验收记录，例如 `{"v":1,"plan_id":"round","plan_sha256":"<完整摘要>","item_id":"R2","outcome":"verified","independent":true,"reviewer":"<验收人>","evidence":"<实际复测结果与出处>"}`。仅交付时用 `outcome="delivered"`，无需验收人和独立验收标记。工作台只展示留存凭据，不替你执行验证。没有凭据时保持待核实。

#### 查看配置来源

1. 打开**配置中心**，在**工程差异**切换“生效值不同”和“仅来源不同”。例如个人和工程都写了 2 轮，工程就固定为 2 轮。日后调整个人默认时，该仓不跟随。
2. 在**偏好与原文**切换个人和工程。个人项的例外统计覆盖全部登记仓。选工程看层级对照或直接查原文。待核查的工程不计入差异。
3. 在**角色模型**核对候选顺序、用途和来源。从运行中的会话跳转时，显示当前候选。实际使用的模型需要会话证据。
4. 在**提示词 Hints**选择工程。合并阅读按团队、本机分仓、个人的顺序追加。工作树中缺少某份文件时，单独回到主检出查找同名文件。缺失、空文件和不可读分别显示。

运行 `loop desktop config-read --schema desktop.v1 --json` 可离线对照。输出含个人偏好和提示原文，仅在本机查阅。

- `personal` 和 `repos[].config` 分别列出个人和工程偏好。`declarations` 只含本层声明，包括显式 `null` 和 `[]`。`sources` 标记来源，`effective` 给出生效值，`same_value` 列出固定同值的工程项。`notices` 提示兼容旧键。校验失败时 `ok=false`，看 `file.error` 和可读原文。未核实绑定的工程不读取工程文件。
- `personal.models` 给出 13 个角色的实际候选来源，`subagent.methods` 标明生效的方法包。`routes` 是当前偏好下的分档默认值。已记录路线见 `observe` 的 `status.issues[].plan`。
- `repos[].registration` 只解释 4 个登记项和轨道规则。`registry.revision` 和各文件的 `revision` 是原始字节的 SHA-256 摘要。`repos[].hints` 依次列出团队、本机分仓提示，顶层 `hints` 是个人提示。原文查阅或搜索时若登记、偏好已变，先刷新再读。

#### 试算偏好草稿

在**配置中心**选中字段和调整范围。个人默认在所有工程间共用，工程设置只针对选中的仓。点**固定当前值**可以保留同值，阻止以后跟随上层变化。在**预览变更**逐层继续调整或移除草稿。移除草稿会撤销这次调整。编辑器里的**移除该层设置**则会试算删键后的继承结果。关闭窗口会丢弃草稿。

也可运行 `loop desktop config-preview --schema desktop.v1 --json`，从标准输入传入一个 JSON 对象。下例把个人审稿上限设为 4，并将工程固定为 2。把 `team/app` 换成已登记的工程。

```json
{
  "edits": [
    {"layer":"personal","key":"review_limit","op":"set","value":4},
    {"layer":"repo","repo":"team/app","key":"review_limit","op":"set","value":2}
  ]
}
```

- 用 `set` 明确给出 `value`。工程的 `review_limit` 设为 `null` 会遮盖个人整数，定型路线按预设取 2。把 `follow.readonly_probe_hints` 设为 `[]` 会清空提示。要恢复继承，用 `"op":"remove"` 并去掉 `value`。
- 可调字段与层见能力目录的 `fields`。同层同仓同字段只传一次。模型和并发只允许个人层。合并主分支始终需要确认。登记项不参与偏好试算。
- `repos[].config.impact` 按字段给出原值、试算值、前后来源和保持原因。只换来源时 `changed=false` 且 `source_changed=true`。筛选外工程一起计算，`ok=false` 的工程单列待核实。
- `routes` 给出直行、定型、实证三档新路线。需要模拟单据显式设置时，在 `edits` 同级加 `"plan":{"confirm":{"需求设计":"开"}}`。可传 `confirm`、`gates`、`review_limit`、`prod_verify`、`retro`，优先于工程、个人与档位预设。试算不改配置、既有路线或运行中的会话。输出只在本机查阅。

#### 保存与恢复偏好

在**预览变更**核对个人默认、工程、文件版本和筛选外影响。点击**确认并保存**只写本次的偏好。登记草稿继续保留。个人设置写本机的 `preferences.yaml`，工程设置写已绑定的主检出内的 `.xxn-loop/preferences.yaml`。不会自动提交 Git。缺少保存能力的引擎仍可试算。

搭档、已登记主检出或独立终端可用 `loop desktop config-apply --schema desktop.v1 --json`。将上例原样保留 `edits`，在同级添加 `"preview_id":"本次试算返回的摘要"`，整个对象从标准输入传入。带 `plan` 的试算不能保存。锁定项、自举工程的工程偏好、工作树、符号链接和无法无损编辑的流式映射或锚点均不可写。

- 返回 0 时核对 `targets` 中的 `verified` 和 `actual` 中的生效值及来源。出现 `WARNING` 时按提示核对，不要重放。
- 返回 1 时检查输入、文件或目标变化，刷新后再次确认。返回 2 表示工作会话无权保存。
- 返回 3 时核对写入条件再试。返回 4 或保存中断时，先刷新**配置中心**或用 `loop desktop config-read --schema desktop.v1 --json` 查看 `recovery.targets`。对照声明和当前值。未写入的工程也可能已经继承了新的个人值。不要覆盖后来修改的文件。
- 多文件逐个替换。窗口只清除已核实目标的草稿，重新试算未完成项后再确认。重启后按文件摘要核实结果，未保存的输入需要重填。要撤销已保存内容，按当前版本重新预览反向调整。

#### 单独保存本机登记

在**配置中心**选择一个工程，打开**工程与轨道**。修改后进入**预览变更**。有多组草稿时，在**本次保存范围**选择登记仓。核对站点、账号、主检出、文件版本和生效值，再点**确认保存本机登记**。其他仓与偏好草稿仍保留。

命令行沿用上面的 `config-preview` 和 `config-apply`。一次只传同一仓的 `registration`，不带 `plan`。例如，先向试算命令传入以下 JSON。

```json
{"edits":[{"layer":"registration","repo":"team/app","key":"default_track","op":"remove"}]}
```

核对 `registration_repo` 和该仓的 `registration.impact`，再提交相同的 `edits` 与返回的 `preview_id`。只有主检出绑定已核实的仓可写。只改本机 Loop 主目录下的 `.loop-config.json` 中对应的 `repos_config` 登记。保存后按上面的步骤核实结果。

- `default_track` 只能设为该仓已声明的轨道。移除后，无轨沿用平台默认，单轨自动选择，多轨须在新路线中指定。
- `allow_offline` 开启时，全局查询可跳过离线仓。显式查询该仓仍会报错。
- `allow_no_ci` 仅在分支无保护、无必需检查且确实没有检查结果时允许按无检查处理。
- `allow_mainline_merge` 控制是否允许代合。保存不提交、不推送、不合并，也不生成、撤销或改写单次授权。关闭再开启后，实际代合仍要核实有效授权、目标快照和检查结果。目标已变须重新确认。

三个开关用 `set` 和布尔值 `true` 或 `false`。用 `remove` 时省略 `value`，恢复关闭。

### 外部助手托管群跟进

先在隔离需求试跑。宿主和 Loop 共用同一台机器的登记、写日志和可信快照。为执行者提供只读代码、只读账号与守门，按 `loop help --method follow` 核对发群授权。群内文字不能授予权限。

1. 搭档在已开工的 `team/demo#1` 执行 `loop record follow --issue team/demo#1 --file start.json`。让宿主准备 `start.json`。

   ```json
   {"action":"开始","group":"验收群","mode":"external","body":"开启跟进"}
   ```

   仅开始可指定 `mode`。省略取个人 `preferences.yaml` 的 `follow.mode`，默认 `native`。工程不能设置此项。工作台“设置 → 群跟进”可选择、预览、保存和删除个人值，下次开始生效。同群同方式同间隔重试复用原记录。

2. 调度查 `loop next --json`，用 `loop brief --action <动作键> --json` 取跟进简报。`follow_mode=external` 只原样投递给已接入的外部宿主。按 `fq_key` 查重，每单仅一份定时和分析。未接入、超时或投递结果未知时通知搭档查原任务，禁止启动原生兜底。模型不决定执行者。
3. 简报不提供本机路径。宿主在 Loop 主目录下创建 `work/team+demo-1/跟进#1/team+demo`。用主仓名把斜线换成加号，单号及尝试号取简报全键。在此固定会话根并挂载守门，核对需求、角色与尝试号。以下示例的 `B` 用实际全键替换。

   ```sh
   B='team/demo#1:brief:跟进#1'
   loop where --issue team/demo#1
   loop claim --brief "$B" --json
   ```

4. 认领成功后将返回的完整 `fq_claim_id` 赋给 `C`，不要截成短号。按完整简报键在 H6 可信会话快照的 `sessions` 报告 `{"state":"running","follow_mode":"external","fq_claim_id":"team/demo#1:claim:跟进#1:1","background_active":true}`。按实际认领和后台任务填值。工作台“运行与巡检 → 群跟进”只有核对通过才显示已接手，点需求进会话可查原记录。
5. 用 `loop config show --repo-dir <主仓检出> --json` 读取 `effective.follow.work_hours` 和 `workdays_only`，默认为工作日 09:00–20:00。按简报间隔启动唯一定时，间隔依次取开始记录、路线、默认 15 分钟。在受管根逐页处理。

   ```sh
   loop follow cursor --issue team/demo#1 --json
   loop follow poll --issue team/demo#1 --group 验收群 --claim "$C" --save-empty-cursor --json
   loop record follow --issue team/demo#1 --claim "$C" --file item.json
   loop follow cursor --issue team/demo#1 --json
   loop record follow --issue team/demo#1 --claim "$C" --file page.json
   ```

   每个缺陷或待拍板事项由宿主各备一份 `item.json`，逐份记账。外部新承诺必带稳定消息 ID。半页失败可重试，按需求、群和消息 ID 复用原评论，作废项不复活。

   ```json
   {"action":"新承诺","group":"验收群","priority":"high","msg_id":"om_1","commitment":"订单 1 导出失败","body":"日志显示超时，代码位置待查，建议核查下游响应"}
   ```

   把游标结果的 `high_priority_bell_text` 交给搭档，附单号、根因、代码位置和建议，未知写明。获授权后才能按规定话术用 `loop follow send --issue team/demo#1 --group 验收群 --claim "$C" --file reply.md --scenario defect-triage` 回复，图片仅用 `loop follow fetch-media --issue team/demo#1 --claim "$C" --message-id om_1 --file-key img_1`。禁止写代码、改环境、改计划或自行承诺。

   整页成功才提交 `page.json`，`cursor` 取实测 `latest_cursor`。闲聊页仅按跟进方法论保存本机水位。

   ```json
   {"action":"摘要","group":"验收群","items":["订单 1 已升级"],"cursor":"1700000000000:om_1","body":"本页已处理"}
   ```

6. 断线先核原任务，原执行者用 `loop claim --resume-claim "$C"` 恢复索引。暂停时挂起，恢复后核原身份。停跟或收尾丢弃未交结果，清理定时并退出。退回原生时搭档先用第一步命令提交 `{"action":"停","group":"验收群","body":"停止跟进"}`。
7. 调度按每个原简报键经终止桥或宿主直接结束，刷新可信快照，执行 `loop stop --action <结束动作键> --json`。从未认领的任务也先撤销投递。外部宿主确认已退出或已取消且未启动后，按原键报 `state=exited`、`background_active=false`、`active_background_tasks=0`。缺键、未核实或仍有后台任务不能切换。按返回结果处理。

   - 返回 `retryable=true` 时补齐可信退出证据，按 `recovery_cmd` 重试。
   - 返回 `stop_fail=true` 时已产生失败门铃。调度把 `bell_key` 和 `url` 交给搭档。搭档清理后台、刷新快照并核实原键退出后，用门铃链接中的评论编号作废该门铃。例如评论编号为 123 时，执行 `loop void --issue team/demo#1 --comment 123 --reason 已核实退出并清空后台`。调度再查 `loop next --json`，用重新给出的结束动作键执行验停。直接重试旧动作可能返回“已失效”。

8. 核对 `stopped=true` 和 `host_verified=true`，按 `claim_release_hint` 处理待释放的认领。确认释放后用 `mode=native` 重新开始，从原群水位续读。高优项保留至生效的计划、设计或确认显式引用、原记录作废或正式收尾。

**离线验证定时和回收**。在源码仓根运行以下示例。它使用临时台账、独立执行进程和本机消息替身，不触达真实群。

```sh
uv run --locked python -m unittest -v gate.tests.test_external_follow.ExternalFollow.test_clocked_delivery_and_stop
```

1. 首份简报停在待投递状态。调度未补开会话，终止桥按原键取消，迟到的认领被拒绝。
2. 第二份简报认领后丢弃回包。重投同一简报复用原认领。执行进程 从简报读取间隔，从配置读取工作时段。时钟从周一 09:00 推进 14 分钟，再推进 1 分钟。到期后才读取一页消息，写入两条高优承诺和一条摘要。
3. 输出 `timer/poll/analysis` 依次表示当前定时任务数、消息读取次数和整页分析次数。外部应为 `[1, 1, 1]`，原生为 `[0, 0, 0]`。停跟后，终止桥取消定时，快照报告原键已退出、后台任务为零。示例核对进程退出和认领释放。

可在上述示例中调整 `advance` 的分钟数和消息页。运行 `uv run --locked python -m unittest gate.tests.test_external_follow` 还可验证并发认领、受控收发与退回原生。

### 4. 按组查看进度和巡检

`status`、`next`、`patrol`、`retro metrics` 都能指定 `--group` 或 `--repo`，两者互斥。`--repo` 可重复、用逗号分隔，或在已登记主检出或已认领工作目录写 `.` 指当前仓。

```bash
loop status --group shop --json
loop next --group shop --json
loop patrol --dry-run --prescreen --group shop --json
loop retro metrics --all-ended --repo acme/api --json
```

批量巡检首次核对所有结单。此后查全部开放单、从上次核验时间前 10 分钟起更新的结单，以及本机运行会话、未释放认领、待对账写入和未结异常。仅正式批量巡检推进水位并裁剪旧锚点。历史单仅改标签可能不更新时间，用 `loop patrol --issue acme/api#40` 强制核查。运行缓存损坏会给出 `WARNING:` 并全扫，预筛冷却损坏时有提醒就唤醒，原文件保留。跟进拉取过滤机器人及消息或发送者标有布尔 `is_agent=true` 的消息，缺省或字符串不算代理。

单需求动作去掉 `--group`，`follow` 的 `--group` 指跟进群名或别名。调度和巡检保持指定范围；按 `--issue` 过滤不得退场，过滤结果不能用于全仓退场或影响其他组。全仓调度/巡检按全仓结果退场；专职 `--group` / `--repo` 调度在同范围空闲并复查一次确认无本范围待办与在途会话后按同等静默/单次业务汇总规则自行退场，专职分组/分仓巡检在同范围确认无活跃会话、待办与 `incomplete_repos` 后仅卸载本范围预筛并停删绑定自身窗口的定时唤醒后自行退场（不动全局或其他组定时器）。换窗交接须先卸载旧窗预筛并停删旧窗定时，新窗新建自身定时（严禁复用旧窗定时或 Webhook）；已冻结或已退场的旧巡检窗若再被唤醒，须当场停删自身定时并确认卸载对应预筛彻底下线，严禁仅口头回复后空转。预筛只更新本机预筛状态，返回 10 就静默等待，0 唤醒同范围正式巡检，1 降级为常规巡检。仅查看时用 `loop patrol --dry-run --group shop --json`。

暂停期间看到 `session_diagnostics` 中的 `paused_suspended`，保留原工作树。搭档用 `loop record run --issue <仓#号> --file run-on.json --json` 恢复开工，文件内容为 `{"state":"on"}`。若返回 `resumable_briefs`，按全限定简报键优先唤醒原会话。宽限期过后仍未恢复的会话由巡检核实失联，调度再换新。

交回时可通过 `host_wakeup_cmd` 唤醒调度，环境变量 `XXN_LOOP_HOST_WAKEUP_CMD` 优先。唤醒告警不重交回执。可信快照确认范围内没有调度在跑或状态不明时，巡检首次补敲等 `grace_seconds`（默认 120 秒），否则和重复补敲一样等 `bell_reminder_minutes`（默认 15 分钟）。管理会话收到上下文或轮数提醒时，核对台账后交接范围和待办，新窗口续接。停会、合进基线或关单时自动尝试回收已释放的工作树和闲置本地工作分支。工作树不干净或提交无法核实时按告警检查现场。

### 5. 从测试分支到主干确认

用 `loop config plan-defaults` 核对三档默认值。搭档代拍板和代裁决有五项边界。

1. 用户须明确授权到单号或批次。
2. 目标与验收不变时只代确认设计、裁决技术或流程问题。方向和核心范围变更、不可逆外部影响、重启用户暂停的外部需求、高危安全或数据一致性分歧未决时由用户决定。代合需另行授权。
3. 复用已有证据，默认单路独立精审，仅对争议、高危分歧或不确定项追加复核。
4. 局部契约缺口做最小修正并更新设计。
5. 确认或裁决记录写明授权、复核、修订和未触红线的依据，向用户说明结果和风险。

以下操作会写入。交付和修复均已合进基线后，搭档或调度执行 `loop merge --to-test --issue <仓#号> --json`，只合一个仓时加 `--repo <参与仓>`。先对所有选中仓预合，再逐仓推送。预合冲突全批停步，根据 `conflict_files` 通知相关方复测。部分推送失败时按 `completed_repos` 和恢复命令处理。测试分支只接收需求基线，禁止反向合入 `loop/*` 或 `loopwork/*`。

主干默认人工合入。先核对目标分支、候选版本、改动范围、检查结果和合并方式。受控代合要求仓库 `allow_mainline_merge: true`、当次确认 `delegate_merge: true`、`targets` 快照一致，且门禁通过。

| 看到的状态 | 搭档或调度的下一步 |
| --- | --- |
| 已有发布 PR 或 MR | 用 `loop merge --mainline --issue <仓#号> --repo <目标仓> --pr 42 --json` 精确复用。也可用本平台的 `'#42'`、`'acme/api#42'` 或 `'!42'`、`'shop/mobile!42'`，或同仓同站点的完整 PR/MR URL，不带凭据、查询串和锚点。 |
| GitHub 仅落后无冲突 | `loop merge --mainline --update-branch --issue <仓#号> --repo <目标仓> --json` 触发正向同步。返回 3 时先读结果，确认双亲新提交与 CI，再由搭档用 `loop reask --ask <全限定提问键>` 重确认。GitLab 落后转修复分支正向合并，禁改写历史。 |
| 主干纯冲突直修 | 阶段 4/5 可在回执填 `mainline_conflict: true`、`conflict_repo`、`conflict_files`。阶段 5 只读，`status` 和 `reason` 均填「卡住」。停会后由搭档引用当前「主干合并冲突」提问，填 `decision: 拒绝` 和 `choice: 转入3.修解冲突`。独立修复分支正向合入发布分支，用 `--merge-method merge` 保留双亲合回基线。复测后重确认新提交。有争议或触限仍须裁决。 |

### 6. 用便签和水位做增量复盘

搭档用 `loop retro notes --add "确认后等了很久才启动" --dimension 流程/方法论 --issue acme/api#42` 记录本机便签。可选维度为 `工程/引擎`、`流程/方法论`、`个人/配置`。跨单复盘由 `models.retro` 指定的独立顶层会话先只读汇报，不在搭档窗口派子任务代跑。

1. 用 `loop retro notes --json` 看便签，`loop retro metrics --all-ended --since-watermark --group shop --json` 看各仓新增和低号补结单。指定起点可改用 `loop retro metrics --all-ended --since-issue acme/api#40 --json`。
2. 成本三分账看有效交付、审稿返工、控制面。四段耗时看有效施工、审稿返工、控制面调度、外部 CI 与人工等待。把调度活跃和静默空窗分开，缺数据写「未提供」。例如只有调度窗口 4800 秒时，活跃和静默都未知。用 `telemetry_coverage` 核对费用样本和已知小计，用 `detection_stage_counts` 区分基线后、主干前、主干后、未知。仅主干后计线上逃逸。
3. 等用户逐项确认。搭档或终端先用 `loop retro notes --resolve-id <编号>` 预览，再按同一选择加 `--apply` 清理。水位单独提交。例如已盘到 48 号，42 号仍在途，用 `loop retro notes --set-watermark acme/api#48 --pending-issue acme/api#42`。每个在途低号都要附上，再查增量，42 号结束时会补入。

### 7. 版本检查、发布说明与原地升级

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
