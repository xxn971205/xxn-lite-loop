# 10 分钟体验指南 (v3.0.0)

本指南演示如何在零个人配置下通过 `uv` 完成 `xxn-lite-loop` 安装、本机体检、3 问仓库接入，并用 `loop` CLI 查看状态、校验设计与导出配置模板。

## 1. 安装与环境体检

前置条件：Git、已登录的 `gh`（或 `glab`），以及 `uv`（不依赖系统 `python3`）。

macOS：

```bash
bash install.sh
```

Windows（PowerShell）：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

验证安装结果并运行零配置环境体检：

```bash
loop --help
loop doctor
```

预期结果：`loop doctor` 返回 `"ok": true`，其 `checks` 数组中 `name == "methods"` 的检查项显示 `common_source` 为 `"默认"`（指向随包 `methods/common.md`），并输出打包的 `loop-guard.sh` / `loop-guard.ps1` 路径。

## 2. 使用隔离目录安全体验（可选）

如果希望体验过程与日常目录完全隔离，可设置 `XXN_LOOP_HOME`：

macOS / Linux：

```bash
export XXN_LOOP_HOME="$(mktemp -d /tmp/xxn-loop-try.XXXXXX)"
```

Windows（PowerShell）：

```powershell
$env:XXN_LOOP_HOME = Join-Path $env:TEMP "xxn-loop-try"
```

## 3. 3 问引导接入仓库（`loop init`）

进入任意已配置 `origin` 远端的 Git 仓库（支持 GitHub 与 GitLab），先用 `--dry-run` 预览扫描结果：

```bash
loop init --dry-run
```

`loop init` 会自动扫描 `git remote get-url origin`、默认分支以及仓库内已有的 CI 工作流文件（如 `.github/workflows/*.yml`、`.gitlab-ci.yml`），不会静默写入任何配置。确认无误后执行：

```bash
loop init
```

按提示回答 3 个问题并确认写入：
1. **单仓还是多仓**：单仓直接回车默认 `single`，多仓选 `multi` 并补充附加仓库。
2. **无 CI 仓库是否开启 `allow_no_ci: true`**：默认 `no`（安全 fail-closed）；仅在确认无分支保护的临时/沙箱仓才按需开启。
3. **本地验证命令**：例如 `uv run pytest` 或 `npm test`（留空则不写入仓库 `.xxn-loop/hints.md`）。

确认后，`loop init` 会原子更新 `<loop_home>/.loop-config.json` 并写入 `<loop_home>/host.yaml`。重复执行幂等，不会覆盖其它已接入仓库。

## 4. 校验配置与导出模板

```bash
# 校验当前仓库与 Loop 根目录配置
loop config check

# 查看生效的五层配置合并结果
loop config show

# 导出带中文注释的个人或工程偏好模板（与 config_schema.py 同源）
loop config template --scope personal
loop config template --scope repo
```

## 5. 常用运行命令速查

```bash
# 查看当前账号负责的未结束 Loop 需求（纯只读 JSON 快照）
loop status --json

# 查看当前推荐的下一步受控动作
loop next --json

# 不知道卡在哪或怎么推进时，调用只读向导
loop help
loop help --skills

# 查看设计文档模板并离线校验
loop template design
loop design-check --file design.md

# 获取跨平台守门 Hook 路径
loop guard --print-hook-paths
```

## 6. 选择流程档位与启动需求

在接入好的仓库中启动需求时，按复杂度选择三档之一：
- **直行**：范围清楚、单仓或低风险改动；
- **定型**：需要正式设计评审、测试期望确认与多阶段拆解；
- **实证**：关键架构改动或高不确定性任务，强调实跑验证证据。

详细规则、角色边界与方法论覆盖说明见 [SKILL.md](../SKILL.md) 与 [docs/forge-adapters.md](forge-adapters.md)。
