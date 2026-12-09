# xxn-lite-loop

`xxn-lite-loop` v3.1.0 是一个基于 GitHub / GitLab 需求单驱动的多会话协作引擎与命令行工具。纯 Python 标准库实现，通过 `uv` 跨平台安装运行（支持 macOS 与 Windows，不依赖系统自带 `python3`，无需 Node.js），零个人配置即可开箱使用。

## 让 Agent 帮你装（可直接复制）

<!-- xxn-lite-loop:bootstrap-prompt:begin -->
```text
请帮我在这台电脑上安装并初始化 xxn-lite-loop。规则：每一步先说明要做什么；任何会写入本机文件的动作先给我看预览，我同意后再执行；不要改动任何业务仓库；不要替我登录任何账号。

1. 检查前置条件：git、uv，以及 gh（GitHub）或 glab（GitLab）是否已安装并已登录。缺什么就告诉我怎么装、怎么登录。
2. 把 https://github.com/xxn971205/xxn-lite-loop 克隆到一个临时目录。按当前系统运行安装脚本：macOS 或 Linux 用 `bash install.sh --dry-run`，Windows 用 `pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -DryRun`。把预览结果给我看，我同意后去掉预览参数正式安装。
3. 运行 `loop doctor --format text`，逐项解释未通过的检查和修复方法，修好后再运行一次直到通过。
4. 运行 `loop guard --print-hook-paths`，按你所在工具支持的方式，把与当前系统匹配的守门脚本挂为“命令执行前拦截”；告诉我你改了哪个配置文件。如果你所在工具做不到，直接告诉我，不要假装做到了。
5. 核验当前工具能力并落盘本机体检档案：对照 `loop doctor --format text` 列出的各项能力中文说明，逐项如实判断你所在工具是否支持，不确定的保持未知。向我汇报时必须用业务大白话讲清当前工具支持哪些能力、缺哪项会怎么降级，不要直接向我抛内部能力编号。经我确认后，再由你按已确认结果运行 `loop doctor --cap <能力=true|false|unknown> --write-host-yaml --format text`（按项重复传 `--cap`；首次未知的项可不传以保持未知，若本机已有旧档案且某项不再确定，则对该项显式传 `unknown` 清回未知）写入本机体检档案。
6. 问我二选一：
   A. 直接零配置启用（推荐）：什么都不用配，跳到第 7 步。
   B. 现在配置个人偏好：运行 `loop config template --scope personal` 拿到模板；逐项问我 models 下各角色槽位（stage、fix、ruling、follow、retro、patrol、partner、scheduler）想用什么，我没回答或说“默认”就保持 null，沿用你所在工具的默认；再问我 confirm（确认节点）和 gates（阶段卡点）要不要改。只修改我明确回答过的值，写到 `loop doctor` 输出里 Loop 根目录下的 preferences.yaml；写之前先备份已有文件。写完运行 `loop config check --json`，不通过就按报错修正，修不好就还原备份。
7. 运行 `loop help`，用大白话告诉我现在的状态和下一步。
```
<!-- xxn-lite-loop:bootstrap-prompt:end -->

## 快速安装（纯 `uv`）

前置条件：Git、已登录的 `gh`（GitHub）或 `glab`（GitLab），以及 [`uv`](https://docs.astral.sh/uv/)（若本机无系统 `python3`，`uv` 会自动托管所需 Python 运行时）。

### macOS

```bash
git clone https://github.com/xxn971205/xxn-lite-loop.git
cd xxn-lite-loop
bash install.sh
```

### Windows（PowerShell）

```powershell
git clone https://github.com/xxn971205/xxn-lite-loop.git
cd xxn-lite-loop
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

常用安装选项：
- `--dry-run` / `-DryRun`：仅预览安装与升级动作，不写入任何文件。
- `--with-helper-skills` / `-WithHelperSkills`：除默认注册 `xxn-lite-loop` 与 `xxn-lite-loop-help` 外，额外注册 21 个随包辅助技能（遇到目标目录已有同名技能时自动跳过、绝不覆盖）。
- 从旧版 v2 升级时，安装脚本会自动清理目标技能安装目录中的旧版 `references/`、`scripts/`、`hooks/` 副本，并检测本机是否残留旧版 `guard-command.mjs` Hook 引用以给出迁移提示。

## 零个人配置冷启动与接入

安装完成后，无需提前编写个人偏好文件，可直接检查环境并开始使用：

```bash
# 1. 环境体检（只读人读输出；加 --write-host-yaml 写入 ~/.xxn-loop/host.yaml）
loop doctor --format text

# 2. 引导式初始化与新仓库 3 问确认接入（单仓/多仓、无 CI 仓 allow_no_ci、本地验证命令）
loop init --dry-run
loop init

# 3. 查看或导出带中文注释的配置模板（与 config_schema.py 同源）
loop config template --scope personal
loop config template --scope repo
loop config check

# 4. 只读求助向导与状态查询
loop help
loop status --json
loop next --json
```

## 核心特性

- **双平台原生适配**：支持 GitHub（`gh`）与 GitLab（`glab`，含自建 GitLab 14.x+），零个人配置冷启动时自动从 `git remote get-url origin` 与当前登录账号解析上下文。详见 [docs/forge-adapters.md](docs/forge-adapters.md)。
- **三档流程控制**：支持**直行**、**定型**、**实证**三档，结合五条不可关闭底线、防漂移原子合入、双向对账与守门 Hook（`loop guard --print-hook-paths`）。
- **结构化状态接口**：`loop status --json` 提供版本化只读 Schema v1 快照。详见 [docs/status-json-schema.md](docs/status-json-schema.md)。
- **可覆盖的默认方法论与只读向导**：随包提供 10 份纯英文文件名的默认方法论（`common.md`、`intake.md`、`planning.md`、`delivery.md`、`fix.md`、`verification.md`、`release.md`、`retro.md`、`ruling.md`、`follow.md`，正文中文）及只读求助技能 `xxn-lite-loop-help`。

## 文档导航

- 技能入口、启动协议与规则底线：[SKILL.md](SKILL.md)
- 从零上手指南（Day-0 / Day-1 / Day-N）：[docs/try-it.md](docs/try-it.md)
- GitHub / GitLab 适配器与安全不变量：[docs/forge-adapters.md](docs/forge-adapters.md)
- `loop status --json` Schema v1 参考：[docs/status-json-schema.md](docs/status-json-schema.md)
- 本仓工程规范与门禁分级：[AGENTS.md](AGENTS.md)
- 反馈与贡献规范：[CONTRIBUTING.md](CONTRIBUTING.md)
