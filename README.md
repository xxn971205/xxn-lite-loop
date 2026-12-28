# xxn-lite-loop

`xxn-lite-loop` 用 GitHub 或 GitLab 需求单协调多个会话。你和搭档确认目标、设计和发布范围，调度按台账安排开发、验证与交付。命令行只用 Python 标准库，通过 `uv` 在 macOS 和 Windows 安装运行，无需系统自带 `python3` 或 Node.js，零个人配置即可使用。

## 一图看懂（四图上手指南）

![01 角色分工与技能选择](docs/images/guide-01-overview.png)

<details>
<summary>02 从安装到第一单上线</summary>

![02 从安装到第一单上线](docs/images/guide-02-onboarding.png)

</details>

<details>
<summary>03 配置菜单与对话示例</summary>

![03 配置菜单与对话示例](docs/images/guide-03-config.png)

</details>

<details>
<summary>04 成长路线与常用指令</summary>

![04 成长路线与常用指令](docs/images/guide-04-roadmap.png)

</details>

## 让 Agent 帮你装（可直接复制）

<!-- xxn-lite-loop:bootstrap-prompt:begin -->
```text
请帮我在这台电脑上安装并初始化 xxn-lite-loop。规则：每一步先说明要做什么；任何会写入本机文件的动作先给我看预览，我同意后再执行；不要改动任何业务仓库；不要替我登录任何账号。

1. 检查前置条件：git、uv，以及 gh（GitHub）或 glab（GitLab）是否已安装并已登录。缺什么就告诉我怎么装、怎么登录。
2. 免克隆安装命令行与技能（推荐）：
   - 先说明将通过 `uv tool install --force --reinstall git+https://github.com/xxn971205/xxn-lite-loop.git` 安装命令行工具 `loop` 和 `loop-install`，我同意后再执行。
   - 再运行 `loop-install --dry-run` 预览技能目录注册动作（若当前工具使用的技能目录不是默认 `~/.agents/skills`，加上 `--target <目录>`；需要同时安装随包辅助技能可加 `--with-helper-skills`）。把预览结果给我看，我同意后去掉 `--dry-run` 正式运行 `loop-install`。
   - 离线或受限网络兜底：如果只有本地 `.whl` 文件（完全离线时需先有兼容的 Python `>=3.11` 运行时），经我同意后运行 `uv tool install --force --reinstall <本地.whl路径>`，再用 `loop-install --dry-run` 预览并在我同意后运行 `loop-install`；如果已有完整本地源码目录，则在源码目录内运行离线脚本预览：macOS 或 Linux 用 `bash install.sh --dry-run`，Windows 用 `pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -DryRun`（完全离线且 `uv` 缓存无构建依赖 `hatchling` 时，同时加上 `--wheel <本地.whl路径>` 或 `-Wheel <本地.whl路径>`），我同意后去掉预览参数正式安装。
3. 运行 `loop doctor --format text`，逐项解释未通过的检查和修复方法，修好后再运行一次直到通过。
4. 运行 `loop guard --print-hook-paths`，把与当前系统匹配的守门脚本挂为“命令执行前拦截”。Windows PowerShell 请使用 `-File` 传参，不要用 `-Command` 拼接。
   - 先确认非交互环境可运行 `loop --version`，或按需改挂工作区级配置。找不到 `loop` 时，Loop 根目录内或显式会话根仍按协议 fail-closed 拒绝，Loop 根目录外仓按协议放行。
   - 按退出码判断的 `PreToolUse` 用 `--protocol exit-code`（0 放行、2 拦截）。仅当客户端读取顶层决策 JSON 时才用 `--protocol decision-json`（拒绝也返回 0）。
   - 客户端不直接读配置时，先启用 Hook 桥接插件并指定配置文件。核对 `matcher` 大小写和 `tool_input` 完整透传。告诉我你改了哪个配置文件，是否已通过客户端验证拦截。无法挂载或尚无认领工作树可验证时，请如实说明。
5. 问我二选一：
   A. 直接零配置启用（推荐）：什么都不用配，跳到第 6 步。
   B. 现在配置个人偏好：运行 `loop config template --scope personal` 拿到模板；逐项问我 models 下 12 个外环槽位和 1 个可选内环槽位（stage、intake、planning、delivery、verification、release、fix、ruling、follow、retro、patrol、scheduler、subagent）想用什么（stage 为 5 个子阶段兜底，fix 到 scheduler 不回退，subagent 仅在本机供内环子代理使用；每槽支持单字符串或有序候选池，候选项可写字符串或带可选 use 用途说明的 `{model, use}`，外环动作与唤醒会透传对应的候选池并按内置规则选优降级），我没回答或说“默认”就保持 null，沿用你所在工具的默认；再问我 confirm（确认节点）和 gates（阶段卡点）要不要改。只修改我明确回答过的值，写到 `loop doctor` 输出里 Loop 根目录下的 preferences.yaml；写之前先备份已有文件。写完运行 `loop config check --json`，不通过就按报错修正，修不好就还原备份。
6. 运行 `loop help`，用大白话告诉我现在的状态和下一步。
```
<!-- xxn-lite-loop:bootstrap-prompt:end -->

## 快速安装（纯 `uv`）

前置条件：Git、已登录的 `gh`（GitHub）或 `glab`（GitLab），以及 [`uv`](https://docs.astral.sh/uv/)（若本机无系统 `python3`，`uv` 会自动托管所需 Python 运行时）。

### 免克隆安装（推荐，macOS / Linux / Windows 通用）

```bash
uv tool install --force --reinstall git+https://github.com/xxn971205/xxn-lite-loop.git
loop-install --dry-run
loop-install
```

常用 `loop-install` 选项与日常更新：

```bash
# 查看当前命令行版本
loop --version

# 联网检查最新版本，并检测技能目录与命令行版本是否一致
loop-install --check

# 查看发布说明（断网或加 --offline 时自动读取随包 CHANGELOG.md）
loop-install --changelog
loop-install --changelog --offline

# 预览并执行原地升级与技能同步
loop-install --upgrade --dry-run
loop-install --upgrade
```

- `--dry-run`：仅预览安装或升级动作，不写入任何文件。
- `--target <目录>`：指定技能安装根目录（可重复传入；默认 `~/.agents/skills`，也可通过环境变量 `XXN_LOOP_SKILL_ROOTS` 指定多个目录）。
- `--with-helper-skills`：除默认注册主技能 `xxn-lite-loop` 及两个原生技能 `xxn-lite-loop-help`、`xxn-lite-loop-retro` 外，额外注册 25 个随包辅助技能（目标目录已有同名技能时自动跳过，绝不覆盖）。
- `XXN_LOOP_NO_UPDATE_CHECK=1`：禁用 `loop-install --check` 与 `loop-install --changelog` 的联网检查（`--changelog` 自动回退读取随包 `CHANGELOG.md`）。

### 离线安装兜底（本地 wheel 或完整源码目录）

完全离线需先准备 Python `>=3.11`。请使用实际的 wheel 文件名。

#### 方式 A：仅有本地 `.whl` 文件（免源码目录，无需构建依赖，跨平台通用）

```bash
uv tool install --force --reinstall ./xxn_lite_loop-4.1.2-py3-none-any.whl
loop-install --dry-run
loop-install
```

#### 方式 B：完整本地源码目录（运行离线脚本）

进入已获取的完整本地源码目录（包含 `SKILL.md` 与 `src/xxn_lite_loop/skills/`）后执行。若处于完全离线且 `uv` 缓存不含构建依赖 `hatchling` 的环境，必须额外传入 `--wheel <本地.whl路径>`（Windows 为 `-Wheel <本地.whl路径>`），或提前预备包含 `hatchling` 的 `uv` 缓存：

##### macOS / Linux

```bash
# 在本地源码目录内执行；完全离线且 uv 缓存不含 hatchling 时追加 --wheel ./xxn_lite_loop-4.1.2-py3-none-any.whl
bash install.sh --dry-run
bash install.sh
```

##### Windows（PowerShell）

```powershell
# 在本地源码目录内执行；完全离线且 uv 缓存不含 hatchling 时追加 -Wheel .\xxn_lite_loop-4.1.2-py3-none-any.whl
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

离线安装脚本同样支持 `--dry-run` / `-DryRun`、`--target` / `-Target`、`--with-helper-skills` / `-WithHelperSkills` 与 `--wheel` / `-Wheel`。安装脚本同步技能资产，清理目标技能目录中的 `references/`、`scripts/`、`hooks/` 遗留副本。检测到失效的守门脚本引用时会提示更新路径。

## 零个人配置冷启动与接入

安装完成后，无需提前编写个人偏好文件，可直接检查环境并开始使用：

```bash
# 1. 纯只读环境体检（检查系统、命令行工具、配置与守门脚本）
loop doctor --format text

# 2. 引导式初始化与新仓库接入（单仓/多仓、无 CI 时是否放行、是否允许代合主干、本地验证命令）
loop init --dry-run
loop init

# 3. 查看基础设施、个人和工程配置模板，再校验本机设置
loop config template --scope json
loop config template --scope personal
loop config template --scope repo
loop config check

# 4. 只读求助向导与状态查询
loop help
loop status --json
loop next --json
```

首次非交互执行 `loop init --confirm` 时，省略 `--allow-mainline-merge` 默认关闭主干代合。重跑时省略该选项和 `--merge-method` 会保留原值。可选 `merge`、`squash` 或 `rebase`，具体取决于平台支持。

安装或确认初始化会把守门脚本同步到 `<loop_home>/hooks/`。用 `loop guard --print-hook-paths` 获取推荐路径，副本与随包脚本一致时优先使用稳定路径。在已认领工作树里按[上手指南](docs/try-it.md#验证客户端确实拦截)用本地强推预演验证客户端拦截。

## 核心特性

- **定型默认等你确认三次**。确认需求设计、进入环境验证和合并主分支。默认关闭复盘，每次尝试最多评审两轮。实证保留从严设置和复盘。
- **内环子代理**。个人 `models.subagent` 仅在本机配置和承接、规划、交付、修复的 `--bundle` 中展示具体候选。未配时在独立上下文沿用当前会话默认模型，已有工程或个人路由时可沿用。

- **双平台原生适配**：支持 GitHub（`gh`）与 GitLab（`glab`，含自建 GitLab 12.6+），零个人配置冷启动时自动从 `git remote get-url origin` 与当前登录账号解析上下文。详见 [docs/forge-adapters.md](docs/forge-adapters.md)。
- **入单前分流与三档流程控制**：极小改动（单仓、零高危面、不改核心业务规则/对外契约/数据模型、体量一眼看完且零歧义）命中**免走 Loop（搭档直改）**可免建单，仍须独立分支/工作树 + 本地快检 + 轻复核 + 单个普通 PR 进主干过 CI 按精确提交合入（同中「免走 Loop」与「直行」归「直行」；直改中途范围扩大、触高危面或需留账则立刻停手转入标准 Loop 按三档判据建单）；其余需求走**直行**、**定型**、**实证**三档，结合五条不可关闭底线、防漂移原子合入、双向对账与防会话跑偏守门 Hook（`loop guard --print-hook-paths`，按宿主协议选 `--protocol exit-code` 或 `--protocol decision-json`）。
- **桌面工具与帮助**。`loop desktop capabilities --schema desktop.v1 --json` 离线列出字段、工具和权限。示例只供查阅和复制。旧引擎仍可读取状态。见[目录用法](docs/try-it.md#桌面工具与帮助)。
- **工程与历史**。用 `loop desktop repos --schema desktop.v1 --json` 核对登记、主检出绑定、就绪和查询覆盖。需要历史时加 `--include-ended`。在主检出运行 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json` 只检查接入缺项。
- **运行与巡检**。用 `loop desktop observe --schema desktop.v1 --json` 同轮查看未停会话、宿主观测、并发占用和排队原因。跨组主线全机计一次，跟进独立计数。查询不启动巡检。
- **需求正文与待办**。用 `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json` 核对主仓、原文、设计和提问证据。可加 `--version 1` 指定设计版本。工作台的回复与新需求只保存为本窗口草稿。
- **复盘中心**。点击**读取历史**核对新增、补结和首次盘点。用 `loop desktop retro-inventory --schema desktop.v1 --json` 对账。`retro-reports` 列出本机报告，`retro-report` 按计划摘要读取。查看[摩擦与改进凭据](docs/try-it.md#核对复盘与改进凭据)不会推进水位。
- **配置中心**。用 `loop desktop config-read --schema desktop.v1 --json` 核对各工程固定了哪些偏好、模型候选从哪里继承，以及三层提示的原文。输出含个人内容，仅在本机查阅。用 `loop desktop config-preview --schema desktop.v1 --json` 从标准输入读取个人与工程草稿，核对筛选外影响和三档新路线。试算不写入。核对目标层、文件版本和影响后，点击**确认并保存**，或从标准输入向 `loop desktop config-apply --schema desktop.v1 --json` 传原 `edits` 和 `preview_id`。在**工程与轨道**中按仓单独确认本机登记。保存策略不会授予代合权限。部分写入时先核对各仓实际值。见[查看配置来源](docs/try-it.md#查看配置来源)。
- **结构化状态接口**：`loop status --json` 提供版本化只读 Schema v1 快照。详见 [docs/status-json-schema.md](docs/status-json-schema.md)。
- 规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。随包文件的硬协议属于第一层，不能覆盖。已装本地完整工程方法论或辅助技能时，默认内环实践自动让位，无需重复执行。
- 用 `loop help --method delivery --bundle` 查看随包方法论。提示词依次加载团队 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md` 和个人全局 `<loop_home>/hints.md`。把分仓文件加入主检出的 `.git/info/exclude`，避免提交个人提醒。
- 独立工作树按文件查找 `.xxn-loop/` 下的提示词、`preferences.yaml` 和模板。当前工作树缺哪个文件，就回退到主检出读取哪个文件，Git 忽略的文件也能生效。日常外发和复盘脱敏都对两边的 `redact.yaml` 取并集，任一侧损坏都会阻止外发。
- 用 `loop help --skills` 查看 27 项技能（25 项 MIT 改编技能和 2 项原生技能）。
- **内置方法论与只读向导**：随包提供 13 份纯英文文件名的默认方法论（`common.md`、`intake.md`、`planning.md`、`delivery.md`、`fix.md`、`verification.md`、`release.md`、`retro.md`、`ruling.md`、`follow.md`、`partner.md`、`scheduler.md`、`patrol.md`，正文中文）及两个原生技能。用 `xxn-lite-loop-help` 查询当前状态，用 `xxn-lite-loop-retro` 复盘已结束的需求。

### 写入前拦截敏感词

个人词典放在 `<loop_home>/redact.yaml`，仓库词典放在 `.xxn-loop/redact.yaml`，都以 `v: 1` 开头。没有词典也能用，仍检查本机路径。日常写入的标题、正文或标签命中规则时，远端零写入。按提示的字段、行号和规则序号脱敏后重试。

`.loop-config.json` 的 `repos_config.<repo>.outbound_redact` 覆盖顶层 `outbound_redact`。默认 `public` 检查个人、目标仓和已知本地参与仓的顶层及 `public_only` 规则。内部仓可设为 `internal`，只检查个人和目标仓顶层。`repo_only` 只检查目标仓顶层。复盘出仓仍检查两层。

用 `loop config check --json` 核对生效策略和词典错误，用 `loop doctor --json` 查看配置漂移。详见[多仓配置与词典示例](docs/try-it.md#6-配置外发敏感词)。

### 仓库、账号和调度范围

用 `loop config template --scope json` 查看 `.loop-config.json`。按[上手指南](docs/try-it.md)替换账号、仓名和路径，运行 `loop config check --json` 核对。

| 要做的事 | 设置和结果 |
| --- | --- |
| 混管多个账号 | `repos_config.<repo>` 按仓填 `forge`、`host`、登录账号 `owner`、主检出 `local_path`。同平台同主机可沿用顶层账号，跨平台或跨主机必须填 `repos_config.<repo>.owner`。 |
| 按项目看进度 | 顶层 `groups` 把组名映射到已登记仓库列表。`status`、`next`、`patrol`、`retro metrics` 任选 `--group` 或 `--repo`，例如 `loop status --group shop --json`。按 `--issue` 过滤不得退场，局部结果不能判定全仓空闲或影响其他组；专职分组/分仓调度与巡检按同范围复查空闲后自行退场（巡检仅卸本范围预筛并停删自身定时器），冻结旧窗再被唤醒须当场停删下线。 |
| 暂停后续跑 | 暂停期间，巡检保留挂起的在途简报。搭档用 `loop record run` 恢复开工时，按返回的 `resumable_briefs` 优先唤醒原会话。 |
| 公网仓与内网仓一起用 | 全局查询保留可达仓结果。普通故障仓列入 `incomplete_repos`，启用并发限额时暂停开新会话。仅在内网可用的仓可设 `repos_config.<repo>.allow_offline` 为 `true`（默认 `false`）。离线时只列入 `offline_skipped_repos`，其他仓继续调度。显式查询离线目标仍报错。 |
| 限制同时开工数 | 个人 `preferences.yaml` 的 `concurrency` 下，`max_mainline_sessions` 限全机主线，`max_group_mainline_sessions` 限各组或未分组单仓，`max_follow_sessions` 单限全机跟进。默认 `null` 不限。共享仓同时占用所属各组名额。 |
| 选择交付分支 | 按仓配置 `tracks` 与 `default_track`。`base` 为起点，`test` 可选，`release` 默认沿用起点规则。精确名或规则列表支持单段 `*`、`?`，禁 `**`、`[]` 及保留的 `loop/`、`loopwork/`。`default_base`、`default_test`、`default_release` 填匹配的确定分支。路线用 `repo_tracks` 选择，未配轨道时从平台默认分支起步并发布。 |

守门 Hook 接受命令目录 `Cwd`、`cwd`、`workdir`、`working_directory`，指向不同目录时拦截。顶层 `cwd` 表示会话目录。客户端无法自动跨窗口编排时，可零个人配置开新窗口粘贴简报接力。自选模型只填当前客户端支持的标识。挂载和接力步骤见[上手指南](docs/try-it.md)。

### 从联调到发布

- 交付与修复合进需求基线后，搭档或调度用 `loop merge --to-test --issue <仓#号>` 单向合入路线绑定的测试分支。禁将测试分支反向合回基线或工作分支。
- 默认人工合主干。代合须仓库 `allow_mainline_merge: true`、本次确认 `delegate_merge: true`、`targets` 快照一致且门禁通过。GitHub 仅落后时用 `loop merge --mainline --update-branch --issue <仓#号>` 正向同步，回读新提交、等 CI 通过后由搭档重确认。GitLab 落后走修复分支正向合并。
- 主干纯冲突直修由搭档按「主干合并冲突」提问拒绝当前合入，选「转入3.修解冲突」。独立修复分支保留双亲合回基线，复测并重新确认。争议或评审触限仍走裁决。
- 自建 GitLab 根据服务端版本适配标签与合并参数，保留非 Loop 标签。大改动触发 `compare_timeout: true` 且未标记 `overflow` 或 `truncated` 为真时，只有祖先判断和提交范围枚举可回退到只读提交图。需要文件差异、结果截断或提交图无法核实时，停止放行。

### 确认、交接和复盘

搭档代拍板和代裁决遵守五项边界。① 用户明确授权到单或批次。② 目标与验收不变时只代确认设计、裁决技术或流程事项。产品方向、核心范围、不可逆操作、重启用户暂停的外部需求和未决高危安全或数据一致性争议交用户决定。③ 复用证据，先单路独立精审，有分歧或不确定才追加复核。④ 最小修正，局部缺口更新设计。⑤ 记录授权、复核、修订及边界依据，说明结果和风险。

交回可用 `host_wakeup_cmd` 唤醒调度，漏接由巡检按快照和等待时长补敲。管理会话到阈值后交接待办，新窗口从台账续接。已释放且核验安全的工作树与闲置本地工作分支会自动回收。

搭档用 `loop retro notes --add "<现象>" --dimension 流程/方法论` 记本机便签。运行 `loop retro metrics --all-ended --since-watermark --json` 盘点各仓水位后的结单和低号补结单。逐项确认后用 `loop retro notes --set-watermark <仓#号>` 更新上限，每个仍在途的低号加一个 `--pending-issue <仓#号>`，再查增量核实。成本三分账为有效交付、审稿返工、控制面。四段耗时为有效施工、审稿返工、控制面调度（活跃与静默空窗分列）、外部 CI 与人工等待。

## 文档导航

- 四图上手指南 · [01 角色分工与技能选择](docs/images/guide-01-overview.png) · [02 从安装到第一单上线](docs/images/guide-02-onboarding.png) · [03 配置菜单与对话示例](docs/images/guide-03-config.png) · [04 成长路线与常用指令](docs/images/guide-04-roadmap.png)
- 技能入口、启动协议与规则底线：[SKILL.md](SKILL.md)
- 从零上手指南（Day-0 / Day-1 / Day-N）：[docs/try-it.md](docs/try-it.md)
- 版本更新日志：[CHANGELOG.md](CHANGELOG.md)
- GitHub / GitLab 适配器与安全不变量：[docs/forge-adapters.md](docs/forge-adapters.md)
- `loop status --json` Schema v1 参考：[docs/status-json-schema.md](docs/status-json-schema.md)
- 本仓工程规范与门禁分级：[AGENTS.md](AGENTS.md)
- 反馈与贡献规范：[CONTRIBUTING.md](CONTRIBUTING.md)
