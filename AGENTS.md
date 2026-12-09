# xxn-lite-loop 工程规范

本文件是本仓库唯一的工程规范源，供日常协作与仓库自举演进共用。若个人习惯与本文件或 Loop 规范冲突，一律以 Loop 规范和本文件为准。

## 1. 运行时与架构底线

- **技术栈**：纯标准库 Python `>=3.11`，由 `uv` 管理锁定依赖（`uv.lock`），运行时零第三方包，须同时通过 macOS 与 Windows 验证。
- **模块规模与依赖图**：`src/xxn_lite_loop/` 内新增或已低于 800 行的模块上限 **800 行**，历史豁免模块仅允许单向收紧且全部严格 **<1,000 行**；AST 零循环依赖；禁止除入口外反向导入 `loop.py`；禁止业务代码访问 `forge.data` 或 `forge.path`（由 `gate/tests/test_command_split_and_commit_stages.py` 强制守护）。
- **三段提交与退出码**：所有写命令严格遵守 Stage A（前置拒绝/未写，`rc=1`）、守门拦截（`rc=2`）、Stage B 可重试故障（`rc=3`）、Stage B 部分已落盘需人工恢复（`rc=4`，输出恢复命令与 JSON）、Stage C 派生同步失败降级告警（`rc=0` + `WARNING:`）。
- **契约与零宿主绑定（决定清单第 18 条）**：任何文档、模板、提示词或运行输出严禁写入特定宿主工具映射、专有工具名或固定模型绑定（由 `check_no_host_call_table` 与 `skills_catalog.py` 守护）。

## 2. 独立检查器隔离

- `gate/checker/indep_checker.py` 与 `gate/checker/test_counterexamples.py` 只能导入 Python 标准库（及检查器测试导入 `indep_checker`），严禁导入 `xxn_lite_loop` 或任何被测实现，由 `gate/run.py --lane boundary` 静态校验。
- **同变更隔离原则**：在同一变更中修改 `src/` 的作者不得修改 `gate/checker/indep_checker.py` 与 `gate/checker/test_counterexamples.py`；检查器与反例库的维护须独立发起变更并单独复核。

## 3. 门禁分级与 CI 分层

| 档位 / 流水线 | 命令或触发时机 | 适用边界 |
| --- | --- | --- |
| 本地 `fast` | `uv run --locked python gate/run.py fast` | 日常开发快检（`boundary` + `unit` + `checker` + `core-scenarios`） |
| 本地 `local` | `uv run --locked python gate/run.py local` | 非内核 PR 与交付前全场景验证（含全部黑盒场景） |
| 本地 `full` | `uv run --locked python gate/run.py full` | 改动内核、状态账本、检查器或发布 PR 时，在终版 SHA 运行 **1 次**共享全量（含穷举） |
| PR CI | `Fast Gate` + 双平台 wheel 洁净舱冷装 | 每次 PR 在 `macos-latest` 与 `windows-latest` 自动执行 |
| 主干 CI | `Full Gate`（Scenarios + Exhaustive） | `push main` 自动执行；主干变红时立即停线修复 |

## 4. 5 类高危面与审稿分级

以下 5 类改动触及安全与数据一致性，必须由非作者独立深审并附可复现验证：
1. 守门 Hook 与命令拦截（`guard*.py`、`hooks/loop-guard.sh` / `.ps1`）
2. I5 角色写权限与工作目录隔离（`paths.py`、`write_ops.py`、`commands_*.py`）
3. 双向对账与写日志恢复（`reconcile.py`、`write_log*.py`、`patrol*.py`）
4. 防漂移原子合并与分支保护/CI 校验（`forge_merge.py`、`forge_github.py`、`forge_gitlab.py`、`commands_merge.py`）
5. 复盘脱敏与外发阻断（`retro_redact.py`、`retro_apply.py`、`retro_report.py`）

纯文档、注释或纯清理类低风险 PR 可免逐个 PR 深审，由需求末独立黑盒终验兜底。

## 5. 合并底线

- 严禁使用 `--admin` 绕过保护规则，严禁强推共享分支。
- 所有合入主分支的 PR 必须按已验证的精确 head SHA 执行 Squash 合并（`--squash --match-head-commit <sha>`），合并后回读主干历史确认提交已落盘。

## 6. 先场景后代码与防老化纪律

- **先场景后代码**：新增或修改对外行为前，先补齐最小可复现单测或黑盒场景；细节回归优先下沉 `gate/tests/` 与 `gate/checker/`，避免黑盒场景膨胀。
- **先硬化后提示词**：发现同类问题反复发生时，优先固化为静态检查、运行时校验或 CI 门禁，确无法静态校验时才补充方法论文字。
- **4 张防老化清单**：新增 CLI 子命令、动作前缀、记录类型或 Forge/Host 接口方法时，必须同步更新所有消费端与 `gate/tests/test_anti_rot_inventories.py`。
- **场景预算棘轮**：严格遵守场景总数、核心场景数、单场景行数与 CLI 调用次数预算（由 `gate/tests/test_scenario_budget_guard.py` 强制守护）。
- **仓库自举通道**：本仓仅维护 `.xxn-loop/hints.md` 作为轻量入口提醒，不提交 `.xxn-loop/preferences.yaml` 或 `.xxn-loop/redact.yaml`，避免覆盖零个人配置默认基线。

## 7. v2 遗留资产退场记录

- 全部 34 个 v2 旧文件（`hooks/`、`scripts/`、`tests/` 下 `.mjs` 及 `references/` 下 7 篇旧文档）已于 2026-12-09 获维护者批准并按 `docs/v2-retirement-plan.md` 完成退场清理，历史快照归档于远端标签 `archive/v2-before-retirement`。
- 禁止在仓库中重新引入旧版 `.mjs` 脚本或 `references/` 目录；保留 `gate/tests/test_repo_bootstrap_and_retirement.py` 守护退场洁净态。
