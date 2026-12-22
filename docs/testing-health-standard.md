# xxn-lite-loop 工程体检规范与「软途硬关」硬闸标准

本文件是本仓库工程体检与「软途硬关（Soft-in-Flight, Hard-at-Gate）」硬闸机制的**唯一规范正文**。受保护阈值与基线唯一配置源为 [policy/health-check.json](../policy/health-check.json)，纯标准库执行入口为 [gate/health_gate.py](../gate/health_gate.py)。`AGENTS.md` §3 仅保留轻量入口指针，不重复抄写规范正文；其余 `AGENTS.md` §2、§4、§5、§6 约束仍以原文为准。

## 1. 适用边界与「软途硬关」总览

- **独立工程门禁边界**：`gate/health_gate.py` 仅作本仓库工程门禁使用，采用纯标准库 Python `>=3.11`（零第三方依赖，兼容 macOS 与 Windows），不进入发行 wheel、不被 `src/xxn_lite_loop/` 导入、不扩展产品 CLI 子命令或四张防老化清单，也不触碰用户级运行目录。
- **软途（Soft-in-Flight）**：日常在途 PR 不因体检到期被阻断。`gate/run.py fast` 在汇总尾部离线调用 `observe`，越线仅打印单行非阻断 `WARNING: health-check due (...)`，耗时 `< 50ms`、零网络、永不改变 `fast` 退出码、严禁递归调用 `fast`；未修改受保护文件的普通 PR 在 CI `verify-policy` 中仅做静态合法性校验即放行。
- **硬关（Hard-at-Gate）**：启动新业务需求前必须运行 `uv run --locked python gate/health_gate.py check --target-issue <N> --milestone <vM.m> [--json]`（未传必要参数时 fail-closed 返回 `2`）。越过任一硬信号且无有效书面一次性 `waiver`，或任一可信取证缺失（`unknown`），一律返回退出码 `2` 硬拦截；唯一解锁路径为完成独立工程体检并刷新 `lastCheckedSha`，或在目标 `OPEN` Issue 上由仓库所有者直接发布书面豁免评论（免改 `policy/health-check.json` 与免开 PR/CI；旧策略文件 `waiver` 保持兼容）。

## 2. 两类客观硬信号与观测边界

硬闸**仅认 2 类客观硬信号**：

| 信号类别 | 触发项标识 | 客观判定条件 |
| --- | --- | --- |
| 节奏信号 | `cadence_prs` | 距 `lastCheckedSha` 沿 `main` 首父链累计合入的已验证 PR 数 `>= thresholds.maxPrsSinceLastCheck` |
| 节奏信号 | `cadence_milestone` | 新需求目标里程碑 `>= nextRequiredMilestone`（按 `^v(0|[1-9]\d*)\.(0|[1-9]\d*)$` 两段整数比较，如 `v4.10 > v4.2`） |
| 性能信号 | `fast_macos` | 对应 `HEAD` 托管绿跑中 `Fast Gate (macos-latest)` 的 `"Run fast gate"` 步骤实测耗时 `>= thresholds.ciFastWarnSeconds.macos` |
| 性能信号 | `fast_windows` | 对应 `HEAD` 托管绿跑中 `Fast Gate (windows-latest)` 的 `"Run fast gate"` 步骤实测耗时 `>= thresholds.ciFastWarnSeconds.windows` |

- **软观测红线**：生产/门禁 Python 行数（LOC）、单文件 `> 1,200` 行热点清单、`testToProdRatio` 仅在 `observe` 输出非阻断趋势信息；**严禁**写入 `policy/health-check.json` 的 `thresholds` 或作为硬阻断条件，Schema 校验层对任何额外键一律硬拒绝。
- **未知优先于豁免**：`check` 阶段若无法证明仓库干净、主干同步、完整 PR 归属或双平台同树绿跑耗时，状态记为 `unknown` 并返回 `exit 2`，任何 `waiver` 均不可覆盖 `unknown`。

## 3. 受保护基线 Schema 与四重防擅改硬闸

### 3.1 `policy/health-check.json` 唯一 Schema

JSON 解析严格拒绝重复键、额外字段、缺失字段、非有限数、布尔冒充整数和字符串数字。顶层固定 9 个必填键：

```json
{
  "schemaVersion": 1,
  "lastCheckedSha": "<40位小写十六进制提交SHA>",
  "lastCheckedDate": "YYYY-MM-DD",
  "lastCheckedIssue": 157,
  "lastCheckedMilestone": "v4.0",
  "nextRequiredMilestone": "v4.1",
  "rulingCommentId": "<正整数数字串>",
  "thresholds": {
    "maxPrsSinceLastCheck": 25,
    "ciFastWarnSeconds": { "macos": 420, "windows": 540 }
  },
  "waiver": null
}
```

- `schemaVersion` 必须为整数 `1`；`nextRequiredMilestone` 必须严格大于 `lastCheckedMilestone`；所有阈值必须为正整数。
- 非空 `waiver`（兼容旧文件模式；新一次性豁免优先走 §3.3 目标 Issue 评论直读）精确包含 7 个必填键（零额外键）：`rulingIssue`（正整数）、`rulingCommentId`（正整数数字串）、`targetIssue`（正整数）、`milestone`（合法 `vM.m`）、`triggers`（非空、无重复，元素仅限 `cadence_prs`、`cadence_milestone`、`fast_macos`、`fast_windows`）、`reason`（非空字符串）、`expiresAt`（合法日历日 `YYYY-MM-DD`）。

### 3.2 四重机械防擅改硬闸（`verify-policy`）

受保护文件集合固定为：`policy/health-check.json`、`gate/health_gate.py`、`docs/testing-health-standard.md`。

1. **受信基线脚本自护**：`.github/workflows/ci.yml` 的 `changes` 作业启用 `fetch-depth: 0`。在 `pull_request` 上，当基线提交 `BASE_SHA` 已含 `gate/health_gate.py` 时，CI 从 `BASE_SHA` 导出受信基线脚本执行 `verify-policy`，候选分支篡改脚本无法自证通过；首次引入前运行当前脚本。`workflow_dispatch` 仅校验当前 `HEAD` 静态 Schema、受保护文件完整与 `lastCheckedSha` 首父链祖先关系，不因历史需求单已关而误报。
2. **软途零阻断**：未改动上述 3 个受保护文件的普通 PR，即使当前已到期，`verify-policy` 仅做静态校验即返回 `exit 0`（零网络调用）。
3. **单向防放宽 + API 实查所有者裁决 + 防重放**：
   - 阈值仅允许不变或收紧（新 `maxPrsSinceLastCheck` 与 `ciFastWarnSeconds.{macos,windows}` 须 `<=` 基线值）；任何上调默认 `exit 2` 硬拒，除非所指裁决评论首非空行 `lh:v1` JSON 显式带 `"allow_threshold_relax": true` 且正文写明对应新数值。
   - 通过 GitHub API 实读 `issues/comments/{rulingCommentId}`，核验：① 属本仓对应 Issue（`#lastCheckedIssue` 或 `#waiver.rulingIssue`）；② 作者为仓库所有者（`user.login == "xxn971205"` 且 `author_association == "OWNER"`）；③ 首非空行匹配 `<!-- lh:v1 {...} -->` 且 `"kind": "ruling"`；④ 正文包含 `"总镖头裁决"`。
   - 推进 `lastCheckedSha` 须沿 `main` 首父链严格前移；除纯 `waiver` 变更外，任何受保护文件变更均要求对应 `#lastCheckedIssue` 在 PR 校验时刻处于 `OPEN` 状态，关单后旧 `rulingCommentId` 永久不可重放。
4. **一次性 `waiver` 完结即死**：`waiver` 所指裁决正文必须显式提及 `#<targetIssue>`；`check` 与 `verify-policy` 放行前 fail-closed 实查 `#<targetIssue>`：一旦当日（UTC）晚于 `expiresAt`、目标单号或里程碑不符、触发项未全覆盖、目标 Issue 已 `CLOSED`、已发可信 `lh:v1` 终局 `receipt`（非空 `acceptance_report`，作者归属限定 `OWNER`/`MEMBER`/`COLLABORATOR`，排除 `CONTRIBUTOR` 与缺失值）或未作废的 `OWNER` `loop:v1` `close` 记录，豁免立即失效返回 `exit 2`。

### 3.3 目标 Issue 评论直读豁免与统一终局校验

为避免一次性豁免反复修改 `policy/health-check.json` 与重跑双平台 CI，`check` 在取证完整且命中硬信号后，单次分页读取目标 `#<targetIssue>` 评论（`per_page=100`、`max_pages=20`；分页超限或 API 错误 fail-closed 返回 `exit 2`、`status="unknown"`，单单超 20 页时迁新单重跑），并按以下优先级校验：

1. **来源 1（直读目标 Issue 书面豁免评论，优先）**：
   - **候选识别**：仅筛选属于 `#<targetIssue>`、作者为仓库所有者（`user.login == "xxn971205"` 且 `author_association == "OWNER"`）且 `id` 为正整数的评论。若首非空行是合法 `lh:v1` JSON 对象，则仅当顶层含 `"waiver"` 键时纳入候选（绝不扫描正文自然语言，避免正文提及 `waiver` 字段的普通授权裁决误顶旧豁免）；若首非空行非合法 `lh:v1` JSON，则先剥离 `loop:v1` 记录块载荷、成对闭合的 Markdown 围栏代码块（含引用块前缀）并跳过非标头区间的单行行内反引号代码字面量（首行未闭合反引号不吞后续真标头，标头 JSON 字符串内的反引号与 `-->` 不截断标头），再扫描剩余正文任意位置 `<!-- lh:v<N>` 标头片段（缺闭合 `-->` 截到文尾以捕获跨行未闭合标头），可解析对象按解码后顶层键含 `"waiver"` 判定，坏 JSON 或未闭合标头按顶层对象键槽位解码含 `"waiver"`（含漏冒号、裸键及 Unicode 转义键，排除值位置与数组元素）时纳入候选。
   - **数值最新 + 严格首行裁定（防回滚）**：按数值 `int(id)` 升序取最新一条候选并严格校验：首非空行须为合法 `lh:v1` JSON 且 `"kind": "ruling"`，正文须含 `"总镖头裁决"` 与 `#<targetIssue>`；`"waiver": null` 表示撤销，非空 `"waiver"` 须严格满足 5 键白名单（`targetIssue` 严格正整数且匹配、`milestone` 合法且匹配、`triggers` 非空无重复且覆盖全部当前触发项、`reason` 非空、`expiresAt` 合法且未过期）。任一项失败直接返回 `exit 2`（`status="due"`），**绝不回退**旧评论或策略文件 `waiver`。撤销评论豁免须追加 `"waiver": null` 评论，不依赖删评。
   - 校验通过返回 `exit 0`、`status="waived"`、`waiverCommentId="<id>"`（字符串），`check --json` 保持既有 13 顶层键不变，并记录 `source=issue_comment` 证据。
2. **来源 2（旧文件 `policy/health-check.json` `waiver` 兼容）**：仅当目标 Issue 无任何可识别 `OWNER` 豁免意图评论时，回退校验 `policy/health-check.json` 既有 `waiver`，复用同一次评论拉取与同一终局判定。
3. **统一终局失效判定（双路径共享）**：
   - `lh:v1` 终局 `receipt`（非空 `acceptance_report`）：作者归属须命中 `OWNER`/`MEMBER`/`COLLABORATOR`，含 `issue_url` 时匹配 `#<targetIssue>`，`OWNER` 且含 `user` 时校验 `user.login == "xxn971205"`。
   - `loop:v1` 真实收尾 `close`（纯标准库独立边界，不复刻跨记录占键折叠）：从 `OWNER` 评论提取 `<!-- loop:v1 ... -->`（允许 `-->` 后带备注）合法 JSON（`v == 1`、非空 `kind`/`key`）；先按逆序计算 `kind == "void"`（`by == "搭档"`、严格正整数 `comment`）作废链，再对未作废 `kind == "close"` 校验自身字段（`by` 为 `搭档` 或 `调度`、非空 `result`、可选字符串列表 `refs`），命中即判豁免失效（普通阶段 `receipt` 与字段不全的伪记录不误杀；误发 `close` 按规范执行 `loop void` 撤销）。
4. **受保护文件改造两跳合规边界**：改动受保护体检文件（且不推进 `lastCheckedSha`、不放宽阈值）时，仓库所有者须在 `OPEN` 需求单发布专用授权 `OWNER` `lh:v1` `ruling` 评论（正文含 `"总镖头裁决"`，与豁免评论职责分离），策略文件仅更新 `lastCheckedIssue` 与 `rulingCommentId`；合入 `main` 落盘前保持该需求单 `OPEN`，落盘后再关单。

## 4. 轻量可信取证算法

硬闸不引入自定义工件压缩包上传，全部依据本地 Git 首父链与 GitHub 原生 REST API 核验：

1. **检出完整性**：`check` 要求工作区干净、非浅克隆，且本地 `HEAD == origin/main == 远端 main`，检查前后核对 `HEAD` 未漂移，同时核验目标 `#<targetIssue>` 为本仓 `OPEN` 状态的 Issue（非 PR）。
2. **已验证 PR 计数**：取 `git rev-list --first-parent --reverse <lastCheckedSha>..HEAD` 区间提交（相同起止为 `0`）。优先单次请求已关闭且目标分支为 `main` 的 PR 列表按 `merge_commit_sha` 匹配；仅对未命中的提交逐条调用 `commits/{sha}/pulls` 补查，校验同仓、目标 `main`、`merged_at` 非空与 `merge_commit_sha` 精确一致并按 PR 号去重。任一提交无法归属、出现歧义或分页残缺即报 `unknown` 并返回 `exit 2`，禁止回退为提交条数估算。
3. **双平台 `Fast Gate` 耗时取证**：计算本地 `HEAD^{tree}`，筛选最近一次与该树等价的成功 CI 运行（`workflow_dispatch` 精确命中 `HEAD`，或已合并 PR 的 `merge_commit_sha == HEAD` 且远端 `commits/{pr_head}` 的 `tree.sha == 本地 HEAD^{tree}`），且同一运行内 `CI Result`、`Fast Gate (macos-latest)`、`Fast Gate (windows-latest)` 均为 `success`。直接读取两份 `Fast Gate` 作业中 `"Run fast gate"` 步骤的 `completed_at - started_at` 耗时；缺任一平台、树不等价或 `CI Result` 非成功均报 `unknown` 并返回 `exit 2`。

## 5. 6 大固定体检维度与三级出口

每次独立工程体检以独立需求单推进：先只读产出量化证据与三级出口，经裁决后按半天级小步串行落地。**严禁**借体检塞入新业务功能、放宽或跳过既有断言。

| 维度 | 固定审查重点 | 关键守卫与边界 |
| --- | --- | --- |
| 1. 代码熵增与状态决策单一源 | 以近 25 PR 返工热点与跨模块共改簇为牵引，审查模块依赖无环、死代码、历史夹具沉淀，以及核心业务状态是否由单一事实源（SSOT）显式建模而非多模块分散回扫历史猜测意图 | 守 `AGENTS.md §1` 依赖图零环与低阅读负担；对外 JSON/台账契约保持兼容，LOC 与 `>1,200` 行热点仅作趋势参考，不按行数机械拆分 |
| 2. 运行时性能与孤儿泄漏 | CLI 冷启动、守门包装器、巡检缓存命中与锁、临时文件、子进程、工作树回收 | 关注真实进程与磁盘残留，保留跨进程锁与人工处置警告 |
| 3. 五类高危面防漂移 | 复核 `AGENTS.md §4` 五类高危面（守门、I5 权限目录、对账写日志、原子合入、复盘脱敏） | 专抓绕过边界的捷径或静默降级补丁，保留既有回归与负例 |
| 4. 提示词、方法与模板信噪比 | 审计 `SKILL.md`、`methods/`、`templates/` 的冲突表述、字符预算、超长单行堆砌与锚点完整度；区分已代码硬化冗余与无代码兜底行为约束 | 严守决定清单第 18 条零宿主/模型绑定；用字符预算与单行可读上限替代纯物理行数硬压以防超长单行假精简，只删已代码硬化重复描述，严禁无对照盲删无代码兜底的行为条款 |
| 5. 独立检查器与反例库保鲜 | 审计 `gate/checker/indep_checker.py` 与 `test_counterexamples.py` 的断言精确度与可维护性 | **严守 `AGENTS.md §2` 同变更隔离**：任何 `gate/checker/` 改动必须拆为独立非 `src/` 作者的单独变更并单独复核，严禁与 `src/` 混改 |
| 6. CI / 快检耗时与测试 ROI | 双平台 `Fast Gate`、并行单测分桶、流水线依赖分层与场景预算棘轮 | 守 `194/198` 与 `58/58` 预算棘轮；任何 `< 50ms` 墙钟微基准须测进程内调用或登记串行尾相位，严禁进入并行桶 |

- **三级出口**：**P0**（本轮核准落地的减法、修复或提速）、**P1**（下一里程碑实测输入项，附量化依据）、**P2**（经核实明确保留的兼容或保护资产）。
- **基线刷新**：全部核准减法与提速合入 `main` 后，由独立变更将 `lastCheckedSha` 推进到已验主干提交，并按双平台托管绿跑实测单向校准 `ciFastWarnSeconds`，合入后回读主干并实跑 `check` 确认放行再关单。

## 6. 入口命令与退出码

| 命令 | 适用时机 | 退出码 |
| --- | --- | --- |
| `uv run --locked python gate/health_gate.py observe [--fast-seconds S] [--json]` | 在途软观测（已挂载于 `gate/run.py fast` 汇总尾部） | 恒为 `0`（仅参数语法错返回 `2`） |
| `uv run --locked python gate/health_gate.py check --target-issue N --milestone vM.m [--json]` | 启动新业务需求前的硬闸放行检查 | `pass` / `waived` 返回 `0`；`due` / `unknown` / 参数或证据错误返回 `2` |
| `python gate/health_gate.py verify-policy [--repo OWNER/REPO] [--base-sha B] [--head-sha H] [--event E] [--json]` | CI `changes` 作业校验受保护文件与策略合法性 | 合规返回 `0`；违规、缺授权或校验失败返回 `2` |

`--json` 输出固定单对象结构，包含键：`schemaVersion`、`mode`、`status`、`headSha`、`targetIssue`、`milestone`、`baselineSha`、`prCount`、`fastMs`（固定 `macos`/`windows` 两键）、`triggers`、`errors`、`waiverCommentId`、`evidence`。
