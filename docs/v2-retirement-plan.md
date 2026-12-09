# v2 旧代码与旧文档退场方案

> **当前状态**：**已执行退场（2026-12-09）**。已获维护者正式批准，删除前已在 `origin/main@0c91681` 打并推送归档标签 `archive/v2-before-retirement`，全部 34 个 v2 旧文件（`hooks/`、`scripts/`、`tests/`、`references/`）已从仓库移除并由 `gate/tests/test_repo_bootstrap_and_retirement.py` 守护退场洁净态。

## 1. 背景与目标

`xxn-lite-loop` v3.0.0 已由纯 Python 标准库（`src/xxn_lite_loop/` + `uv`）完整替代基于 Node.js 的 v2 `.mjs` 运行时与旧 `references/` 规范。为避免仓库长期并存两套实现导致误读与维护成本上升，本方案列出全部待退场文件、影响面、回滚方式、获批后的执行步骤，以及 v3 预览版用户迁移到纯英文 `methods/*.md` 的操作清单。

## 2. 一手全仓盘点摘要（基线 `origin/main@3919eed8`）

| 分类 | 范围说明 | 处置方式 |
| --- | --- | --- |
| 正式运行时（v3） | `src/xxn_lite_loop/**`、`pyproject.toml`、`uv.lock`、`.python-version` | **永久保留** |
| 长期核心门禁与 CI | `gate/checker/indep_checker.py`、`test_counterexamples.py`、`gate/scenarios/`、`gate/exhaustive/`、`gate/probes/`、`gate/tests/`、`.github/workflows/ci.yml` | **永久保留** |
| 正式文档与仓库元信息 | `AGENTS.md`、`.xxn-loop/hints.md`、`README.md`、`SKILL.md`、`CONTRIBUTING.md`、`docs/`、`install.sh`（及后续 PR B 交付的 `install.ps1`）、Issue 模板 | **永久保留** |
| 一次性演练资产 | `drill/`、`gate/checker/drill_*.py`、`test_drill_scorer.py`、`gate/tests/test_drill_sandbox.py` / `test_host_bridge.py` / `test_live_recorder.py` | 已在 PR A 卸载 |
| **v2 退场资产（共 34 个文件）** | `hooks/` (2)、`scripts/` (14)、`tests/` (11)、`references/` (7) | **已于 2026-12-09 删除**（归档标签 `archive/v2-before-retirement`） |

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

1. **对 v3.0.0 运行时与 CI 零影响**：`pyproject.toml` 打包范围限定在 `src/xxn_lite_loop/`；`gate/run.py` 与 `.github/workflows/ci.yml` 的核心运行逻辑均不依赖 `hooks/`、`scripts/`、`tests/` 或 `references/`。但仓内有两处**冻结期守护单测**须在退场 PR 同步调整（见第 6 节）。
2. **对已安装旧版 v2 的本机用户（需在 PR B 交付 v3.0.0 安装器后执行）**：
   - 待 PR B 交付并合入 v3.0.0 的纯 `uv` 安装脚本（`install.sh` 与 `install.ps1`）后，用户执行升级安装会自动清理目标技能目录（`~/.agents/skills/xxn-lite-loop`、`~/.claude/skills/xxn-lite-loop`）下的旧版 `references/`、`scripts/`、`hooks/` 副本；
   - 若检测到本机 Hook 配置仍指向旧版 `guard-command.mjs`，v3.0.0 安装脚本会明确提示替换为 `loop-guard.sh` / `loop-guard.ps1`。
   - 注：在 PR B 合入前，当前仓内旧版 `install.sh` 尚不具备上述清理与提示能力，因此**严禁在 PR B 验收完成前执行退场**。
3. **对仍在运行旧版 v2 的外部脚本**：若本机仍有未迁移的外部脚本直接调用 `node .../scripts/loopctl.mjs`，需在批准退场前切换到 `loop` CLI，或在清理前保留退场归档 Git Tag。

## 5. 批准前置检查与回滚方式

- **前置检查（缺一不可）**：
  1. PR B（`loop init`、`3.0.0` 双平台纯 `uv` 安装脚本 `install.sh`/`install.ps1` 及脱离源码树 wheel 洁净舱冷装 CI）已合入 `main` 且双平台 CI 全绿；
  2. 已在 **macOS（执行 `install.sh`）与 Windows（执行 `install.ps1`）双平台分别**预埋旧 v2 安装目录的实测环境中验证：两套 v3.0.0 安装器均能彻底清理目标技能目录中的旧 `references/`、`scripts/`、`hooks/` 副本，并对残留 `guard-command.mjs` 给出迁移提示；
  3. 维护者真机试手放行，确认本机不再依赖 `scripts/loopctl.mjs`、`hooks/guard-command.mjs` 或旧版 `~/.config/dev-loop`。
- **回滚方式**：
  1. 执行删除前先打保护标签（如 `git tag archive/v2-before-retirement <pre-delete-sha>`）；
  2. 若删后需临时找回任意旧文件或整体回滚，直接 `git revert <retirement-merge-sha>` 或 `git checkout archive/v2-before-retirement -- hooks scripts tests references` 即可完整无损恢复。

## 6. 获批后执行步骤（一键清理与同步测试调整）

待维护者明确批准且第 5 节前置检查全部满足后，在最新干净 `main` 分支按以下步骤发起独立清理 PR：

```bash
# 1. 打退场前归档标签（便于随时按标签查阅或回滚）
git tag archive/v2-before-retirement origin/main
git push origin archive/v2-before-retirement

# 2. 基于 origin/main 切清理分支并删除全部 34 个 v2 旧文件
git checkout -b chore/retire-v2-assets origin/main
git rm -r hooks scripts tests references
```

3. **在同一清理 PR 中同步更新两处冻结期守护测试与两处文档（漏改会导致门禁必败）**：
   - 更新 `gate/tests/test_repo_bootstrap_and_retirement.py`：将 `test_v2_retirement_plan_lists_all_34_files_and_none_are_deleted` 改为校验上述 34 个路径已全部从仓库移除（不存在于磁盘）；
   - 更新 `gate/tests/test_hooks_e2e.py`：移除检验 `hooks/guard-command.mjs` 与 `hooks/install-hooks.mjs` 相对 `origin/main` 零修改的冻结期断言段；
   - 更新仓根 `AGENTS.md` 第 7 节（解除 v2 禁删红线）并更新本文件顶部状态为「已执行退场」。
4. **运行全场景门禁确认全绿后提交 PR，按已验证 head SHA Squash 合入**：

```bash
uv run --locked python gate/run.py local
```

## 7. 附：v3 预览版（`3.0.0a0`）升级到 `3.0.0` 方法论英文文件名一次性切换指引

为消除 Windows/wheel/Git 下的中文文件名编码与转义隐患，`src/xxn_lite_loop/methods/*.md` 在正式发布前一次性切换为纯 ASCII 英文文件名（正文保持中文，**不保留旧中文文件名运行期兼容分支**）。已写入 Git 台账的历史 issue 在 `loop status --json` 中回放不受影响；若曾在预览版（`3.0.0a0`）创建过本机自定义方法论或未提交的复盘报告草稿，请按以下映射一次性更名：

| 旧中文文件名（`3.0.0a0`） | 新英文文件名（`3.0.0`） |
| --- | --- |
| `methods/通用.md` | `methods/common.md` |
| `methods/需求承接.md` | `methods/intake.md` |
| `methods/需求规划.md` | `methods/planning.md` |
| `methods/阶段交付.md` | `methods/delivery.md` |
| `methods/修复.md` | `methods/fix.md` |
| `methods/环境验证.md` | `methods/verification.md` |
| `methods/上线准备.md` | `methods/release.md` |
| `methods/采集分析复盘.md` | `methods/retro.md` |
| `methods/裁决.md` | `methods/ruling.md` |
| `methods/跟进.md` | `methods/follow.md` |

- **本机个人方法论覆盖**：在当前生效的 Loop 根目录（默认 `~/.xxn-loop`，若设置了 `XXN_LOOP_HOME` 则以该目录为准）的 `<loop_home>/methods/` 下，将对应的旧中文文件名重命名为右列英文文件名；其中 `common.md` 可通过 `loop doctor` 的 `methods.common_source` 与 `methods.common_path` 核对，其余阶段方法论（如 `delivery.md`、`retro.md`）可在对应阶段简报中核对「方法论来源与路径」。
- **未提交的复盘报告草稿**：将报告中的 `repeated_noncompliance[].target_method_file` 与 `items[].target.method_file` 替换为右列英文路径，再重新运行 `loop retro validate --file <报告> --json`。
