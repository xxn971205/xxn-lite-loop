# xxn-lite-loop 工程规范

本文件是本仓库唯一的工程规范源，供日常协作与仓库自举演进共用。若个人习惯与本文件或 Loop 规范冲突，一律以 Loop 规范和本文件为准。

## 1. 运行时与架构底线

- **引擎与 CLI 技术栈**：纯标准库 Python `>=3.11`，由 `uv` 管理锁定依赖（`uv.lock`），运行时零第三方包，须同时通过 macOS 与 Windows 验证。
- **可选桌面依赖例外**（#373 方案 C）。仅仓根 `desktop/` 可使用 Node.js `>=22.6`、esbuild `0.25.12`、随源 Preact `11.2.0`（保留 MIT 许可）、Electron 和边界 TypeScript 类型。依赖清单、`pnpm-lock.yaml`、构建、验收夹具和桌面产物均留在该目录。引擎与 CLI 保持纯标准库，安装脚本不调用桌面工具，wheel 与 sdist 均排除 `/desktop`。合成场景仅用于验收，现场快照和个人草稿不进入仓库或发行包。
- **模块边界与依赖图**：按职责内聚与低阅读负担自然拆分模块，不设机械行数硬上限；`src/xxn_lite_loop/` 内必须保持 AST 零循环依赖、禁止除入口外反向导入 `loop.py`、禁止业务代码访问 `forge.data` 或 `forge.path`（由 `gate/tests/test_command_split_and_commit_stages.py` 强制守护）。
- **三段提交与退出码**：所有写命令严格遵守 Stage A（前置拒绝/未写，`rc=1`）、守门拦截（`rc=2`）、Stage B 可重试故障（`rc=3`）、Stage B 部分已落盘需人工恢复（`rc=4`，输出恢复命令与 JSON）、Stage C 派生同步失败降级告警（`rc=0` + `WARNING:`）。
- **契约与零宿主绑定（决定清单第 18 条）**：任何文档、模板、提示词或运行输出严禁写入特定宿主工具映射、专有工具名或固定模型绑定（由 `check_no_host_call_table` 与 `skills_catalog.py` 守护）。

## 2. 独立检查器隔离

- `gate/checker/indep_checker.py` 与 `gate/checker/test_counterexamples.py` 只能导入 Python 标准库（及检查器测试导入 `indep_checker`），严禁导入 `xxn_lite_loop` 或任何被测实现，由 `gate/run.py --lane boundary` 静态校验。
- **同变更隔离原则**：在同一变更中修改 `src/` 的作者不得修改 `gate/checker/indep_checker.py` 与 `gate/checker/test_counterexamples.py`；检查器与反例库的维护须独立发起变更并单独复核。

## 3. 门禁分级与 CI 分层

| 档位 / 流水线 | 命令或触发时机 | 适用边界 |
| --- | --- | --- |
| 本地 `fast` | `uv run --locked python gate/run.py fast` | 日常开发快检（`boundary` + `unit` + `checker` + `core-scenarios`） |
| 本地 `local` / `full` | `uv run --locked python gate/run.py local` / `full` | 按需自查与排障，不作为合并前置 |
| `loop/**` PR CI | `pull_request`（目标分支非 `main`，`tier=loop`） | 每次在 `ubuntu-latest` 与 `windows-latest` 执行 `Fast Gate`；改动打包路径（`packaging=true`）时追加 `Wheel Cleanroom Cold Install (ubuntu-latest)`，改动引擎路径（`engine=true`）时追加 `Full Gate - Scenarios (ubuntu-latest)`；零 `macos-latest` 占用且不跑 `Full Gate - Exhaustive`，由 `CI Result` 按 `tier=loop` 真值表汇总放行 |
| `main` PR CI | `pull_request`（目标分支为 `main`，`tier=full`） | macOS 与 Windows 每次执行 Fast Gate 和 wheel 洁净舱冷装，`engine=true` 时两端追加 Full Gate - Scenarios。macOS 在单个 `fast-gate-macos` 作业内依次执行三步，Windows 分作业执行。Ubuntu 仅执行 `changes`、`ci-result` 和引擎变更时的 `full-gate-exhaustive`。引擎与打包路径以 `.github/workflows/ci.yml` 的 `changes` 为准。唯一必过检查为 `CI Result`，合并前分支须与 `main` 同步，合入后不重跑 |
| 手动 CI | `workflow_dispatch`（强制 `tier=full`、`engine=true`、`packaging=true`） | 改动 CI 自身，或需在任意分支复核双平台全量与 macOS 单作业顺序链路时手动触发 |

- **桌面检查**。`desktop/`、引擎 Python 代码、共享契约和 Schema、`pyproject.toml`、关联检查或工作流改动时，以及手动 CI 时，在现有 Fast Gate 作业末尾单独执行 [桌面检查](desktop/README.md)。`loop/**` 使用 Ubuntu 和 Windows，`main` 与手动 CI 使用 macOS 和 Windows。保持 `Run fast gate` 计时独立。必跑子步骤全部成功才回传成功标记，`CI Result` 按平台核对。
- **合并前组合探针**。首次请求主干合并确认前，核准本地目标与候选提交，在仓根运行 `uv run --locked python gate/probes/pre_merge_combo_probe.py --target <主干SHA> --candidate <候选SHA>`（Git ≥ 2.38）。探针离线合成 Git 树，在临时目录导入全包并核对方法论单篇、行数、行长与总字符预算。成功时记录树 ID、模块数和剩余字符数。遇到冲突、导入失败、预算超限或命令错误时，先排除问题再请求确认。
- **日常 PR 推进节奏**：本地仅跑 `fast` 与改动定向单测（不与 CI 重复跑全量场景），并在本地独立分支/工作树完成非作者独立验证、修完阻断项后再一次性推送开 PR 触发对应档位的 CI，避免未验先推导致 CI 反复取消重跑。
- **工程体检与「软途硬关」入口**：唯一规范见 `docs/testing-health-standard.md`，受保护基线见 `policy/health-check.json`，执行脚本见 `gate/health_gate.py`。日常 `gate/run.py fast` 尾部仅离线观测提醒；新业务需求启动前必跑 `uv run --locked python gate/health_gate.py check --target-issue <N> --milestone <vM.m>`，越线或取证不全返回 `2` 阻断；CI `changes` 作业运行受信基线 `verify-policy` 守护受保护文件。

## 4. 5 类高危风险面

以下 5 类改动触及安全与数据一致性，修改时须补齐可复现验证并由非作者独立复核（具体验证、止损与按需深审遵循上层协作流程，本仓不另设多轮审稿阶梯）：
1. 守门 Hook 与命令拦截（`guard*.py`、`hooks/loop-guard.sh` / `.ps1`）
2. I5 角色写权限与工作目录隔离（`paths.py`、`write_ops.py`、`commands_*.py`）
3. 双向对账与写日志恢复（`reconcile.py`、`write_log*.py`、`patrol*.py`）
4. 防漂移原子合并与分支保护/CI 校验（`forge_merge.py`、`forge_github.py`、`forge_gitlab.py`、`commands_merge.py`）
5. 复盘脱敏与外发阻断（`retro_redact.py`、`retro_apply.py`、`retro_report.py`）

**独立检查器高危复核**。修改 `gate/checker/indep_checker.py` 的状态机重放、写入转移校验或不变量（`I1..I8`）核心逻辑时，须遵守第 2 节的隔离原则，严禁与 `src/` 同单修改。须在 `gate/checker/test_counterexamples.py` 补齐可复现正反例，并由非作者独立深度复核。阻塞项须绑定对应的 `I1..I8`、`AC-N`、`TE-N` 或 `CN`。

## 5. 合并底线

- 严禁使用 `--admin` 绕过保护规则，严禁强推共享分支。
- 所有合入主分支的 PR 必须按已验证的精确 head SHA 执行 Squash 合并（`--squash --match-head-commit <sha>`），合并后回读主干历史确认提交已落盘。

## 6. 先场景后代码与防老化纪律

- **先场景后代码**：新增或修改对外行为前，先补齐最小可复现单测或黑盒场景；细节回归优先下沉 `gate/tests/` 与 `gate/checker/`，避免黑盒场景膨胀。
- **文件夹具**。涉及换行、BOM 或拒写的单测用 `gate/tests/fs_fixtures.py` 的 `write_bytes_exact`、`read_bytes_exact`、`snapshot_bytes`、`assert_bytes_unchanged` 逐字节核对。隐藏项用 `create_hidden_entry` 和 `is_hidden_entry`。用 `read_only_path` 临时限制权限，依赖 POSIX 拒写时通过 `chmod_lock_enforced()` 判断当前进程是否受限。
- **先硬化后提示词**：发现同类问题反复发生时，优先固化为静态检查、运行时校验或 CI 门禁，确无法静态校验时才补充方法论文字。
- **4 张防老化清单**：新增 CLI 子命令、动作前缀、记录类型或 Forge/Host 接口方法时，必须同步更新所有消费端与 `gate/tests/test_anti_rot_inventories.py`。
- **对外表面同变更同步规范**。新增、修改或收紧 CLI 子命令及参数、`.loop-config.json` 或 `preferences.yaml` 配置结构、角色协作边界、守门 Hook 协议、复盘或状态输出契约时，必须在同一变更中更新所有受影响的入口，确保外部用户和角色会话零翻源码即可完成配置和使用。
  - 逐项核对 `SKILL.md`、`src/xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md`、`src/xxn_lite_loop/skills/xxn-lite-loop-retro/SKILL.md`、`README.md`、`docs/try-it.md`、`src/xxn_lite_loop/config_template.py`、CLI `--help` 和 `src/xxn_lite_loop/methods/*.md`。
  - 直接说明当前最新单一规则，禁止补丁式历史叙事。运行时检测到本机残留配置或目录时，保留诊断提示。严禁丢失、暗降或隐藏既有公开能力。
  - `fast` 快检通过 `gate/tests/test_onboarding_docs.py` 和 `gate/tests/test_public_surface_parity.py` 检查上述要求。
- **场景预算棘轮**：核心场景不超过 58 个，总场景不超过 198 个。遵守 CLI 调用次数预算与耗时软告警/硬熔断（由 `gate/tests/test_scenario_budget_guard.py` 强制守护）。
- **跨仓通用性**：本仓 CI 作业名、门禁命令与校验器实现细节留在工程层，不写入通用产品和使用文档。校验自由正文时按协议解析结构化字段，避免用本仓关键词误拦外部仓。由 `gate/tests/` 随快检验证文案边界、跨模块协议一致性和外部仓零配置首单。
- **仓库自举通道**：本仓仅维护 `.xxn-loop/hints.md` 作为轻量入口提醒，不提交 `.xxn-loop/preferences.yaml` 或 `.xxn-loop/redact.yaml`，避免覆盖零个人配置默认基线。

## 7. v2 遗留资产退场边界

- v2 旧目录（`hooks/`、`scripts/`、`tests/` 下 `.mjs` 及 `references/`）已退场并归档于远端标签 `archive/v2-before-retirement`，禁止重新引入；由 `gate/tests/test_repo_bootstrap_and_retirement.py` 守护退场洁净态。

## 8. 本仓自举 CLI 空窗升级护栏

- 本仓有活跃需求、未停会话或涉及本仓的未释放认领（`<loop_home>/claims/*.json` 中 `released_at` 为空）时，禁止原地刷新本机 `~/.local/bin/loop`，避免在途会话与已装 CLI 漂移。
- 日常核验本机已装 `loop` 与 `main` 预期安装包清单是否对齐，运行 `uv run --locked python gate/self_host_upgrade.py status`（对齐返回 `0`，漂移返回 `1`）。
- 仅在自然空窗期通过 `uv run --locked python gate/self_host_upgrade.py upgrade` 升级：按需求主仓、参与仓和认领归属检查本仓空窗。外仓主单涉及本仓时，即使尚未加入也要检查。纯外仓活动不阻断升级。本仓查询不全、认领损坏或旧版状态无法排除本仓参与时返回 `2`。通过检查后重装，逐字节核验 0 差异，并将 `{upgraded_at, from_sha, to_sha}` 原子追记至 `<loop_home>/state/cli-upgrade-history.jsonl`（不写入仓库工作树）。
