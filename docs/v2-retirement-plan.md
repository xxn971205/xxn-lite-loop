# v2 旧代码与旧文档退场方案

> **当前状态**：本方案仅作审批交付；**当前仓库内全部 34 个 v2 旧文件均保持字节完好、未修改、未删除**。须待维护者明确批准后，再另起独立清理 PR 执行删除。

## 1. 背景与目标

`xxn-lite-loop` v3.0.0 已由纯 Python 标准库（`src/xxn_lite_loop/` + `uv`）完整替代基于 Node.js 的 v2 `.mjs` 运行时与旧 `references/` 规范。为避免仓库长期并存两套实现导致误读与维护成本上升，本方案列出全部待退场文件、影响面、回滚方式及获批后的执行步骤。

## 2. 一手全仓盘点摘要（基线 `origin/main@3919eed8`）

| 分类 | 范围说明 | 处置方式 |
| --- | --- | --- |
| 正式运行时（v3） | `src/xxn_lite_loop/**`、`pyproject.toml`、`uv.lock`、`.python-version` | **永久保留** |
| 长期核心门禁与 CI | `gate/checker/indep_checker.py`、`test_counterexamples.py`、`gate/scenarios/`、`gate/exhaustive/`、`gate/probes/`、`gate/tests/`、`.github/workflows/ci.yml` | **永久保留** |
| 正式文档与仓库元信息 | `AGENTS.md`、`.xxn-loop/hints.md`、`README.md`、`SKILL.md`、`CONTRIBUTING.md`、`docs/`、`install.sh`、`install.ps1`、Issue 模板 | **永久保留** |
| 一次性演练资产 | `drill/`、`gate/checker/drill_*.py`、`test_drill_scorer.py`、`gate/tests/test_drill_sandbox.py` / `test_host_bridge.py` / `test_live_recorder.py` | 已在 PR A 卸载 |
| **v2 待退场资产（共 34 个文件）** | `hooks/` (2)、`scripts/` (14)、`tests/` (11)、`references/` (7) | **本方案审批通过后删除** |

## 3. 待退场文件完整清单（34 个，零遗漏）

### 3.1 `hooks/`（2 个）
- `hooks/guard-command.mjs`
- `hooks/install-hooks.mjs`

### 3.2 `scripts/`（14 个）
- `scripts/forge.mjs`
- `scripts/guard.mjs`
- `scripts/loopctl.mjs`
- `scripts/sync-mirrors.mjs`
- `scripts/lib/action-messages.mjs`
- `scripts/lib/common.mjs`
- `scripts/lib/lark-im.mjs`
- `scripts/lib/outbox.mjs`
- `scripts/lib/review-journal.mjs`
- `scripts/lib/review-state.mjs`
- `scripts/lib/slot-claims.mjs`
- `scripts/lib/status-view.mjs`
- `scripts/lib/tick-dispatch.mjs`
- `scripts/lib/tick.mjs`

### 3.3 `tests/`（11 个）
- `tests/simulate-all-flows.mjs`
- `tests/simulate-v2-guards-and-hooks.mjs`
- `tests/v22-drill.test.mjs`
- `tests/v22-u1.test.mjs`
- `tests/v22-u3.test.mjs`
- `tests/v22-u4.test.mjs`
- `tests/v22-u5.test.mjs`
- `tests/v22-u6.test.mjs`
- `tests/v22-u7.test.mjs`
- `tests/v22-u8.test.mjs`
- `tests/v23-grading.test.mjs`

### 3.4 `references/`（7 个）
- `references/controller.md`
- `references/lifecycle.md`
- `references/patrol-and-notify.md`
- `references/review-and-dispatch.md`
- `references/roles.md`
- `references/templates.md`
- `references/tiers.md`

## 4. 影响面与兼容性评估

1. **对 v3.0.0 运行时与 CI 零影响**：`pyproject.toml` 打包范围限定在 `src/xxn_lite_loop/`；`gate/run.py` 与 `.github/workflows/ci.yml` 均不依赖 `hooks/`、`scripts/`、`tests/` 或 `references/`。
2. **对已安装旧版 v2 的本机用户**：
   - 用户升级执行 v3.0.0 的 `install.sh`（macOS）或 `install.ps1`（Windows）时，安装脚本会自动清理目标技能目录（`~/.agents/skills/xxn-lite-loop`、`~/.claude/skills/xxn-lite-loop`）下的旧版 `references/`、`scripts/`、`hooks/` 副本；
   - 若检测到本机 Hook 配置仍指向旧版 `guard-command.mjs`，安装脚本会明确提示替换为 `loop-guard.sh` / `loop-guard.ps1`。
3. **对仍在运行旧版 v2 的外部脚本**：若本机仍有未迁移的外部脚本直接调用 `node .../scripts/loopctl.mjs`，需在批准退场前切换到 `loop` CLI，或在清理前保留最后一个含 v2 的 Git Tag。

## 5. 批准前置检查与回滚方式

- **前置检查**：
  1. v3.0.0 双平台冷装与实操试手验收通过；
  2. 确认本机不再依赖 `scripts/loopctl.mjs`、`hooks/guard-command.mjs` 或旧版 `~/.config/dev-loop`。
- **回滚方式**：
  1. 执行删除前先打保护标签（如 `git tag archive/v2-before-retirement <pre-delete-sha>`）；
  2. 若删后需临时找回任意旧文件或整体回滚，直接 `git revert <retirement-merge-sha>` 或 `git checkout archive/v2-before-retirement -- hooks scripts tests references` 即可完整无损恢复。

## 6. 获批后执行步骤（一键清理命令）

待维护者明确批准后，在最新干净 `main` 分支按以下步骤发起独立清理 PR：

```bash
# 1. 打退场前归档标签（便于随时按标签查阅或回滚）
git tag archive/v2-before-retirement origin/main
git push origin archive/v2-before-retirement

# 2. 基于 origin/main 切清理分支并删除全部 34 个 v2 旧文件
git checkout -b chore/retire-v2-assets origin/main
git rm -r hooks scripts tests references

# 3. 更新 AGENTS.md 第 7 节（解除 v2 禁删红线）并更新本文件状态为「已执行退场」
# 4. 运行门禁确认全绿后提交 PR 并按已验证 SHA Squash 合入
uv run --locked python gate/run.py local
```
