# xxn-lite-loop

`xxn-lite-loop` v3.0.0 是一个基于 GitHub / GitLab 需求单驱动的多会话协作引擎与命令行工具。纯 Python 标准库实现，通过 `uv` 跨平台安装运行（支持 macOS 与 Windows，不依赖系统自带 `python3`，无需 Node.js），零个人配置即可开箱使用。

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
- `--with-helper-skills` / `-WithHelperSkills`：除默认注册 `xxn-lite-loop` 与 `loop-help` 外，额外注册 21 个随包辅助技能（遇到目标目录已有同名技能时自动跳过、绝不覆盖）。
- 从旧版 v2 升级时，安装脚本会自动清理目标技能安装目录中的旧版 `references/`、`scripts/`、`hooks/` 副本，并检测本机是否残留旧版 `guard-command.mjs` Hook 引用以给出迁移提示。

## 零个人配置冷启动与接入

安装完成后，无需提前编写个人偏好文件，可直接检查环境并开始使用：

```bash
# 1. 环境体检（只读；加 --write-host-yaml 写入 ~/.xxn-loop/host.yaml）
loop doctor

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
- **可覆盖的默认方法论与只读向导**：随包提供 10 份纯英文文件名的默认方法论（`common.md`、`intake.md`、`planning.md`、`delivery.md`、`fix.md`、`verification.md`、`release.md`、`retro.md`、`ruling.md`、`follow.md`，正文中文）及只读求助技能 `loop-help`。

## 文档导航

- 技能入口与规则底线：[SKILL.md](SKILL.md)
- 10 分钟上手体验：[docs/try-it.md](docs/try-it.md)
- GitHub / GitLab 适配器与安全不变量：[docs/forge-adapters.md](docs/forge-adapters.md)
- `loop status --json` Schema v1 参考：[docs/status-json-schema.md](docs/status-json-schema.md)
- 本仓工程规范与门禁分级：[AGENTS.md](AGENTS.md)
- 反馈与贡献规范：[CONTRIBUTING.md](CONTRIBUTING.md)
- v2 遗留资产退场方案：[docs/v2-retirement-plan.md](docs/v2-retirement-plan.md)
