<div align="center">

<img src="docs/images/logo.png" width="120" alt="Lite Loop Logo" />

# xxn-lite-loop

**用 GitHub / GitLab 需求单驱动多会话协同开发——零配置开跑、跨平台桌面工作台与安全治理一体化的轻量工程闭环**

<p>
  <img src="https://img.shields.io/badge/Python-%E2%89%A53.11%20%E7%BA%AF%E6%A0%87%E5%87%86%E5%BA%93-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+ 纯标准库" />
  <img src="https://img.shields.io/badge/%E8%BF%90%E8%A1%8C%E4%BE%9D%E8%B5%96-Zero-2EA043?style=flat-square" alt="零运行时依赖" />
  <img src="https://img.shields.io/badge/Forge-GitHub%20%7C%20GitLab-24292F?style=flat-square&logo=git&logoColor=white" alt="GitHub & GitLab" />
  <img src="https://img.shields.io/badge/%E6%A1%8C%E9%9D%A2%E5%B7%A5%E4%BD%9C%E5%8F%B0-macOS%20%7C%20Windows-0969DA?style=flat-square" alt="macOS & Windows 桌面工作台" />
  <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#一图看懂四图上手指南">一图看懂</a> ·
  <a href="#让-agent-帮你装可直接复制">Agent 一键安装</a> ·
  <a href="#快速安装纯-uv">快速安装</a> ·
  <a href="#零个人配置冷启动与接入">零配置接入</a> ·
  <a href="#核心特性">核心特性</a> ·
  <a href="#桌面工作台macos--windows">桌面工作台</a> ·
  <a href="#写入前拦截敏感词">外发敏感词拦截</a> ·
  <a href="#文档导航">文档导航</a>
</p>

</div>

---

`xxn-lite-loop` 用 GitHub 或 GitLab 需求单协调多个会话：你和**搭档**确认目标、设计与发布范围，**调度**按结构化台账自动安排开发、独立审稿、环境验证与受控交付，**巡检**持续看护在途会话与异常恢复。

| 核心亮点 | 解决什么问题 |
| --- | --- |
| **零依赖、零配置开跑** | 命令行仅使用 Python 标准库，通过 `uv` 在 macOS、Linux 与 Windows 一键安装，无需系统自带 `python3` 或 Node.js，零个人配置即可开工。 |
| **可审计的多会话闭环** | 需求单即单一事实源；结合**免走 Loop + 三档流程**、**五条不可关闭底线**、**防漂移原子合入**与**防跑偏守门 Hook**，长程协作可控可回溯。 |
| **桌面工作台与安全治理** | 同仓提供 macOS 与 Windows 桌面工作台（全局态势、运行巡检、正文阅读、复盘中心、配置试算落盘），并内置写入前敏感词硬拦截与复盘脱敏。 |

---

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

---

## 让 Agent 帮你装（可直接复制）

> [!TIP]
> 直接将下方提示词发给你的 Agent，它会自动检查环境、先预览再安装、完成体检与守门脚本挂载，并引导零配置启用。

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

---

## 快速安装（纯 `uv`）

前置条件：`git`、已登录的 `gh`（GitHub）或 `glab`（GitLab），以及 [`uv`](https://docs.astral.sh/uv/)（若本机无系统 `python3`，`uv` 会自动托管所需 Python 运行时）。

### 免克隆安装（推荐，macOS / Linux / Windows 通用）

```bash
uv tool install --force --reinstall git+https://github.com/xxn971205/xxn-lite-loop.git
loop-install --dry-run
loop-install
```

<details>
<summary><strong>常用选项、版本检查与日常升级</strong></summary>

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

| 参数 / 环境变量 | 说明 |
| --- | --- |
| `--dry-run` | 仅预览安装或升级动作，不写入任何文件。 |
| `--target <目录>` | 指定技能安装根目录（可重复传入；默认 `~/.agents/skills`，也可通过 `XXN_LOOP_SKILL_ROOTS` 指定多个目录）。 |
| `--with-helper-skills` | 除默认注册主技能 `xxn-lite-loop` 及两个原生技能 `xxn-lite-loop-help`、`xxn-lite-loop-retro` 外，额外注册 25 个随包辅助技能（目标目录已有同名技能时自动跳过，绝不覆盖）。 |
| `XXN_LOOP_NO_UPDATE_CHECK=1` | 禁用 `loop-install --check` 与 `loop-install --changelog` 的联网检查（`--changelog` 自动回退读取随包 `CHANGELOG.md`）。 |

</details>

<details>
<summary><strong>离线安装兜底（本地 wheel 或完整源码目录）</strong></summary>

完全离线需先准备 Python `>=3.11`。请使用实际的 wheel 文件名。

#### 方式 A：仅有本地 `.whl` 文件（免源码目录，无需构建依赖，跨平台通用）

```bash
uv tool install --force --reinstall ./xxn_lite_loop-4.5.1-py3-none-any.whl
loop-install --dry-run
loop-install
```

#### 方式 B：完整本地源码目录（运行离线脚本）

进入已获取的完整本地源码目录（包含 `SKILL.md` 与 `src/xxn_lite_loop/skills/`）后执行。若处于完全离线且 `uv` 缓存不含构建依赖 `hatchling` 的环境，必须额外传入 `--wheel <本地.whl路径>`（Windows 为 `-Wheel <本地.whl路径>`），或提前预备包含 `hatchling` 的 `uv` 缓存：

- **macOS / Linux**

```bash
# 在本地源码目录内执行；完全离线且 uv 缓存不含 hatchling 时追加 --wheel ./xxn_lite_loop-4.5.1-py3-none-any.whl
bash install.sh --dry-run
bash install.sh
```

- **Windows（PowerShell）**

```powershell
# 在本地源码目录内执行；完全离线且 uv 缓存不含 hatchling 时追加 -Wheel .\xxn_lite_loop-4.5.1-py3-none-any.whl
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

离线安装脚本同样支持 `--dry-run` / `-DryRun`、`--target` / `-Target`、`--with-helper-skills` / `-WithHelperSkills` 与 `--wheel` / `-Wheel`。安装脚本同步技能资产，清理目标技能目录中的 `references/`、`scripts/`、`hooks/` 遗留副本；检测到失效的守门脚本引用时会提示更新路径。

</details>

---

## 零个人配置冷启动与接入

安装完成后，无需提前编写个人偏好文件，直接检查环境并开始使用：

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

> [!NOTE]
> - 首次非交互执行 `loop init --confirm` 时，省略 `--allow-mainline-merge` 默认关闭主干代合；重跑时省略该选项和 `--merge-method` 会保留原值（合并方式可选 `merge`、`squash` 或 `rebase`，取决于平台支持）。
> - 安装或确认初始化会把守门脚本同步到 `<loop_home>/hooks/`。用 `loop guard --print-hook-paths` 获取推荐路径，副本与随包脚本一致时优先使用稳定路径；在已认领工作树里按[上手指南](docs/try-it.md#验证客户端确实拦截)用本地强推预演验证客户端拦截。

---

## 核心特性

```mermaid
flowchart LR
    U["用户"] <--> P["搭档<br/>目标·设计·确认"]
    P --> I[("Git 需求单台账<br/>GitHub / GitLab")]
    I --> S["调度<br/>按台账派单与合入"]
    I --> T["巡检<br/>在途看护与异常复核"]
    S --> W["独立工作树<br/>开发 · 审稿 · 验证 · 修复"]
    W -->|"精确提交 + CI 门禁"| M["测试 / 主干发布"]
    I -.->|"只读观测 · 配置试算"| D["桌面工作台<br/>macOS / Windows"]
```

### 入单前分流与三档流程控制

极小改动命中**免走 Loop（搭档直改）**时可免建单，仍须独立分支/工作树 + 本地快检 + 轻复核 + 单个普通 PR 进主干过 CI 按精确提交合入；同中「免走 Loop」与「直行」一律归「直行」，直改中途范围扩大、触高危面或需留账则立刻停手**转入标准 Loop 按三档判据建单**。其余需求按三档推进，并全程遵守**五条不可关闭底线**、防漂移原子合入、双向对账与防会话跑偏守门 Hook（`loop guard --print-hook-paths`，按宿主协议选 `--protocol exit-code` 或 `--protocol decision-json`）：

| 档位 | 适用范围 | 默认节奏与把关 |
| --- | --- | --- |
| **免走 Loop（搭档直改）** | 单仓、零高危面、不改核心业务规则/对外契约/数据模型、体量一眼看完且零歧义 | 免建单；独立分支/工作树 + 本地快检 + 轻复核 + 单 PR 过 CI 按精确提交合入 |
| **直行** | 边界清晰的小需求或单点修复 | 精简卡点，聚焦交付与主干合并确认 |
| **定型** | 常规迭代与跨模块需求 | **定型默认等你确认三次**（需求设计、进入环境验证、合并主分支）；默认关闭复盘，每次尝试最多评审两轮 |
| **实证** | 复杂架构、高危面或需完整留痕的重大交付 | 保留从严设置、独立验证闭环与跨单复盘 |

### 桌面工作台（macOS & Windows）

同仓在独立 `desktop/` 目录交付 macOS 与 Windows 桌面客户端，复用引擎唯一规则源，由引擎统一维护字段、权限、试算与落盘协议；构建与验收指引见 [desktop/README.md](desktop/README.md)。

| 工作台模块 | 对应协议与能力边界 |
| --- | --- |
| **桌面工具与帮助** | `loop desktop capabilities --schema desktop.v1 --json` 离线列出字段、工具与权限；示例只供查阅和复制，旧引擎仍可读取状态。见[目录用法](docs/try-it.md#桌面工具与帮助)。 |
| **工程与历史** | `loop desktop repos --schema desktop.v1 --json` 核对登记、主检出绑定、就绪与查询覆盖（历史加 `--include-ended`）；主检出运行 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json` 只检查接入缺项。 |
| **运行与巡检** | `loop desktop observe --schema desktop.v1 --json` 同轮查看未停会话、宿主观测、并发占用与排队原因；跨组主线全机计一次，跟进独立计数，查询不启动巡检。 |
| **需求正文与待办** | `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json` 核对主仓、原文、设计与提问证据（可加 `--version 1` 指定设计版本）；工作台的回复与新需求只保存为本窗口草稿。 |
| **复盘中心** | 点击**读取历史**核对新增、补结与首次盘点，用 `loop desktop retro-inventory --schema desktop.v1 --json` 对账；`retro-reports` 列出本机报告，`retro-report` 按计划摘要读取；查看[摩擦与改进凭据](docs/try-it.md#核对复盘与改进凭据)不会推进水位。 |
| **配置中心** | `loop desktop config-read --schema desktop.v1 --json` 仅在本机核对偏好固定项、模型继承来源与三层提示原文；`loop desktop config-preview --schema desktop.v1 --json` 从标准输入读取个人与工程草稿 JSON，试算筛选外影响与三档新路线（不写入）；核对目标层、文件版本与影响后点击**确认并保存**，或从标准输入向 `loop desktop config-apply --schema desktop.v1 --json` 传原 `edits` 与 `preview_id`；在**工程与轨道**按仓单独确认本机登记，保存策略不会授予代合权限，部分写入时先核对各仓实际值。见[查看配置来源](docs/try-it.md#查看配置来源)。 |

### 群跟进由谁执行

默认用原生会话。已有外部助手时，可按[接入示例](docs/try-it.md#外部助手托管群跟进)挂载守门和宿主快照。个人偏好 `follow.mode` 可选 `native` 或 `external`，工程不可覆盖。搭档记开始时的 `mode` 优先。更改偏好只影响下次开始。

调度按简报 `follow_mode` 只派一份。外部投递结果未知时先查原任务。工作台“运行与巡检”显示本次选择和实际接手证据，点进会话能查摘要和承诺。切换前先停、验退并释放。停跟保留未处理的高优事项。

### 核心治理、平台适配与随包能力

- **双平台原生适配**：支持 GitHub（`gh`）与 GitLab（`glab`，含自建 GitLab 12.6+），零个人配置冷启动时自动从 `git remote get-url origin` 与当前登录账号解析上下文。详见 [docs/forge-adapters.md](docs/forge-adapters.md)。
- **结构化状态接口**：`loop status --json` 提供版本化只读 Schema v1 快照，便于脚本、工作台与外部观测集成。详见 [docs/status-json-schema.md](docs/status-json-schema.md)。
- **四层规则优先级与提示词继承**：Loop 规范 > 工程规范 > 随包方法论 > 提示词（随包硬协议属于第一层，不可覆盖；已装本地完整工程方法论或辅助技能时，默认内环实践自动让位）。运行 `loop help --method delivery --bundle` 查看随包方法论；提示词依次加载团队 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md`（建议加入主检出 `.git/info/exclude`）与个人全局 `<loop_home>/hints.md`。
- **独立工作树按文件回退**：工作树按文件查找 `.xxn-loop/` 下的提示词、`preferences.yaml` 与模板，缺失项自动回退到主检出读取（Git 忽略文件同样生效）；日常外发与复盘脱敏均对两侧 `redact.yaml` 取并集，任一侧损坏即阻断外发。
- **内环子代理**：个人 `models.subagent` 仅在本机配置及承接、规划、交付、修复的 `--bundle` 中展示具体候选；未配时在独立上下文沿用当前会话默认模型，已有工程或个人路由时可沿用。
- **内置方法论与原生技能**：随包提供 13 份纯英文文件名的默认方法论（`common.md`、`intake.md`、`planning.md`、`delivery.md`、`fix.md`、`verification.md`、`release.md`、`retro.md`、`ruling.md`、`follow.md`、`partner.md`、`scheduler.md`、`patrol.md`，正文中文）及 27 项技能（25 项 MIT 改编辅助技能 + 2 项原生技能，运行 `loop help --skills` 查看）；用 `xxn-lite-loop-help` 只读查询状态，用 `xxn-lite-loop-retro` 复盘已结束的需求。

### 写入前拦截敏感词

个人词典放在 `<loop_home>/redact.yaml`，仓库词典放在 `.xxn-loop/redact.yaml`，均以 `v: 1` 开头；即使未配词典，仍默认拦截本机路径。日常写入的标题、正文或标签一旦命中规则，**远端零写入**，按提示的字段、行号与规则序号脱敏后重试。

`.loop-config.json` 中 `repos_config.<repo>.outbound_redact` 覆盖顶层 `outbound_redact`：

| 策略值 | 检查范围 | 适用场景 |
| --- | --- | --- |
| `public`（默认） | 个人词典、目标仓与已知本地参与仓的顶层及 `public_only` 规则 | 开源仓、公开仓 |
| `internal` | 个人词典与目标仓顶层规则 | 公司/团队内部私有仓 |
| `repo_only` | 仅目标仓顶层规则 | 需按仓独立控制脱敏规则的场景 |

> [!NOTE]
> 复盘出仓始终检查个人与仓库两层词典。使用 `loop config check --json` 核对生效策略与词典错误，用 `loop doctor --json` 检查配置漂移；详见[多仓配置与词典示例](docs/try-it.md#6-配置外发敏感词)。

### 仓库、账号和调度范围

用 `loop config template --scope json` 查看 `.loop-config.json`，按[上手指南](docs/try-it.md)替换账号、仓名与路径后运行 `loop config check --json` 核对。

| 要做的事 | 设置与运行行为 |
| --- | --- |
| **混管多个账号** | `repos_config.<repo>` 按仓填 `forge`、`host`、登录账号 `owner`、主检出 `local_path`。同平台同主机可沿用顶层账号，跨平台或跨主机必须填 `repos_config.<repo>.owner`。 |
| **按项目看进度** | 顶层 `groups` 将组名映射到已登记仓库列表；`status`、`next`、`patrol`、`retro metrics` 任选 `--group` 或 `--repo`（如 `loop status --group shop --json`）。单需求动作去掉 `--group`，`follow` 的 `--group` 指跟进群名或别名。按 `--issue` 过滤不得退场，局部结果不能判定全仓空闲或影响其他组；专职分组/分仓调度与巡检按同范围复查空闲后自行退场（巡检仅卸本范围预筛并停删自身定时器），冻结旧窗再被唤醒须当场停删下线。 |
| **裁决后改路线** | “待您裁决”已答改计划或回需求规划时，搭档在 `loop record plan` 加 `--refs`，照抄等待提示的本地提问键。新路线须立即生效。 |
| **交付或修复重开** | 看简报第 4 节。失败返工带上次反例、修法、验证结果和首错点。失联换新标明证据缺口，改设计重做只注明来源。 |
| **暂停后续跑** | 暂停期间巡检保留挂起的在途简报；搭档用 `loop record run` 恢复开工时，按返回的 `resumable_briefs` 优先唤醒原会话。 |
| **公网仓与内网仓混用** | 全局查询保留可达仓结果；普通故障仓列入 `incomplete_repos`（启用并发限额时暂停开新会话）。仅在内网可用的仓可设 `repos_config.<repo>.allow_offline` 为 `true`（默认 `false`），离线时只列入 `offline_skipped_repos`，其他仓继续调度；显式查询离线目标仍报错。 |
| **限制同时开工数** | 个人 `preferences.yaml` 的 `concurrency` 下，`max_mainline_sessions` 限全机主线，`max_group_mainline_sessions` 限各组或未分组单仓，`max_follow_sessions` 单限全机跟进（默认 `null` 不限）；共享仓同时占用所属各组名额。 |
| **选择交付分支** | 按仓配置 `tracks` 与 `default_track`：`base` 为起点，`test` 可选，`release` 默认沿用起点规则；精确名或规则列表支持单段 `*`、`?`，禁 `**`、`[]` 及保留的 `loop/`、`loopwork/`。`default_base`、`default_test`、`default_release` 填匹配的确定分支，路线用 `repo_tracks` 选择；未配轨道时从平台默认分支起步并发布。 |

守门 Hook 接受命令目录 `Cwd`、`cwd`、`workdir`、`working_directory`，指向不同目录时拦截；顶层 `cwd` 表示会话目录。客户端无法自动跨窗口编排时，可零个人配置开新窗口粘贴简报接力，自选模型只填当前客户端支持的标识；挂载与接力步骤见[上手指南](docs/try-it.md)。

### 从联调到发布

- **验收准备**。规划时按测试期望列出资源和授权。调度派发环境验证前，按项目要求核对当前基线的安装包、签名和独立审查记录。缺项先补，待授权的操作由搭档说明费用并确认。
- **修复后复验**。第一次验收跑全部测试期望。修复后默认重跑原问题、受影响项和缺少有效通过证据的项。未受影响的已通过项须注明证据出处和复用理由。涉及核心链路、影响范围不清或明确要求全量时，全部重跑。新合入后，即使没重开阶段 4 也要重新核对。简报列出 `impact` 时，交付者或修复者在 `checks` 声明影响范围。验收者独立核对，按简报逐项提交 TE 证据，漏项、复用来源不符或扩验缺理由都会被拒收。即使无业务影响也须逐笔实跑 `CHANGE-1` 等改动检查。

在工作台的**需求详情 → 进展**中，点阶段 4 的**查看依据**追溯实测记录。展开**重新规划**，粘贴候选计划，点**预估复验**核对待合入单元和必验范围。

用 `loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json` 查看复验依据。加 `--plan-stdin` 从标准输入试算候选计划，不落账。阶段 4 设置 `full_retest: true` 可要求全量，已完成时须同时重开 4。

删除阶段 4 后若预览提示缺口，请恢复阶段 4，或在其余交付合入、修复和问题处理完毕后重新签发独立交付简报，逐项实测并合入。旧简报不能覆盖签发后的合入、验收重开或有效回执。
- **单向合测试分支**：交付与修复合进需求基线后，搭档或调度用 `loop merge --to-test --issue <仓#号>` 单向合入路线绑定的测试分支，严禁将测试分支反向合回基线或工作分支。
- **默认人工合主干与受控代合**：代合须同时满足仓库 `allow_mainline_merge: true`、本次确认 `delegate_merge: true`、`targets` 快照一致且门禁全绿。GitHub 仅落后时用 `loop merge --mainline --update-branch --issue <仓#号>` 正向同步，回读新提交、等 CI 通过后由搭档重确认；GitLab 落后走修复分支正向合并。
- **主干纯冲突直修**：由搭档按「主干合并冲突」提问拒绝当前合入并选「转入3.修解冲突」，独立修复分支保留双亲合回基线，复测并重新确认；争议或评审触限仍走裁决。
- **自建 GitLab 与超时降级护栏**：按服务端版本适配标签与合并参数并保留非 Loop 标签；大改动触发 `compare_timeout: true` 且未标记 `overflow` 或 `truncated` 为真时，仅祖先判断和提交范围枚举可回退到只读提交图，需要文件差异、结果截断或提交图无法核实时停止放行。

### 确认、交接和复盘

- **搭档代拍板与代裁决五项边界**：① 用户明确授权到单或批次；② 目标与验收不变时仅代确认设计、裁决技术或流程事项（产品方向、核心范围、不可逆操作、重启用户暂停的外部需求与未决高危安全/数据一致性争议交用户决定）；③ 复用证据，先单路独立精审，有分歧或不确定才追加复核；④ 最小修正，局部缺口更新设计；⑤ 记录授权、复核、修订及边界依据，说明结果与风险。
- **自动唤醒与工作树回收**：交回可用 `host_wakeup_cmd` 唤醒调度，漏接由巡检按快照和等待时长补敲；管理会话到阈值后交接待办，新窗口从台账续接；已释放且核验安全的工作树与闲置本地工作分支自动回收。
- **跨单复盘与量化度量**：搭档用 `loop retro notes --add "<现象>" --dimension 流程/方法论` 记本机便签，运行 `loop retro metrics --all-ended --since-watermark --json` 盘点各仓水位后的结单和低号补结单；逐项确认后用 `loop retro notes --set-watermark <仓#号>` 更新上限（仍在途低号各加 `--pending-issue <仓#号>`）再查增量核实。度量拆分为**成本三分账**（有效交付、审稿返工、控制面）与**四段耗时**（有效施工、审稿返工、控制面调度［活跃与静默空窗分列］、外部 CI 与人工等待）。仅主干合入后首次检出的问题计线上逃逸。费用缺项时看已知小计和有效样本数，详见[复盘口径](docs/status-json-schema.md#复盘样本与检出节点)。

---

## 文档导航

| 文档 / 图解 | 说明 |
| --- | --- |
| **四图上手指南** | [01 角色分工与技能选择](docs/images/guide-01-overview.png) · [02 从安装到第一单上线](docs/images/guide-02-onboarding.png) · [03 配置菜单与对话示例](docs/images/guide-03-config.png) · [04 成长路线与常用指令](docs/images/guide-04-roadmap.png) |
| [SKILL.md](SKILL.md) | 技能入口、启动协议与五条不可关闭底线 |
| [docs/try-it.md](docs/try-it.md) | 从零上手指南（Day-0 / Day-1 / Day-N、桌面目录用法、多仓配置与词典示例） |
| [desktop/README.md](desktop/README.md) | 桌面工作台（macOS & Windows）构建、原型对照、定向检查与打包说明 |
| [CHANGELOG.md](CHANGELOG.md) | 完整版本更新日志 |
| [docs/forge-adapters.md](docs/forge-adapters.md) | GitHub / GitLab 适配器与安全不变量 |
| [docs/status-json-schema.md](docs/status-json-schema.md) | `loop status --json` Schema v1 结构化参考 |
| [AGENTS.md](AGENTS.md) | 本仓工程规范、高危风险面、门禁分级与自举升级护栏 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 反馈与贡献规范 |
