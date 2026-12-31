# `loop status --json` 状态接口参考（Schema v1）

`loop status --json` 提供版本化、纯只读的需求状态快照，以 Git 事实为主源，并结合只读 H6 宿主会话快照与基于 `write-log.jsonl` 推导的在途子评论证据经状态机折叠模型推算（与 `loop next` 保持一致），不要求预先配置个人偏好，不对 Git 远端或本机磁盘产生任何写入副作用。

机器可校验的 JSON Schema Draft 2020-12 定义位于 [`src/xxn_lite_loop/schemas/status.v1.schema.json`](../src/xxn_lite_loop/schemas/status.v1.schema.json)，所有顶层与子对象均启用 `additionalProperties: false`（`Workdir` 的多仓路径字典分支除外，该字段支持字符串、字符串列表、仓库路径映射或 `null`）。

## 命令用法

```bash
# 查看当前负责人所有未结束（未打 loop:已结束）的 loop 需求状态
loop status --json

# 精准查看单个需求（无论是否已打 loop:已结束，只要属于当前负责人且带 loop 标签即返回）
loop status --json --issue <repo>#<number>

# 包含已结束（loop:已结束）需求的全量列表（若底层 Forge 适配器不支持全量列出已结束需求，命令显式返回错误，不静默漏数）
loop status --json --include-ended
```

`status`、`next` 和 `patrol` 默认扫描全部登记仓库。用 `--repo team/api,team/web` 或重复传入 `--repo` 按需求主仓筛选。用 `--repo .` 选择当前主检出、传统工作目录或已认领工作树所属的仓库。巡检仍须满足原有目录权限。

也可在 `.loop-config.json` 添加 `"groups": {"apps": ["team/api", "team/web"]}`，然后运行 `loop status --json --group apps`。组名与仓库名忽略大小写，成员须已登记。`--repo` 和 `--group` 二选一。同时指定 `--issue` 时，该需求必须在所选范围内。

启用任一并发上限后，系统先扫描全部登记仓库，算完在跑会话和本轮候选的名额，再按 `--issue`、`--repo` 或 `--group` 筛选结果。若 `incomplete_repos` 非空，所有开会话动作暂停，`waiting[].on` 为 `搭档`，`why` 列出查询失败的仓库。巡检只对选中范围对账，`patrol --dry-run --prescreen` 为全局、各组和各仓库组合分别记录唤醒时间。

全局查询按仓读取。部分仓不可达时，命令返回 `0` 并保留健康仓结果。`loop status` 不带 `--json` 时仍输出列表，未查全或跳过的仓写入标准错误。`next --json`、`help --json` 和 `patrol --dry-run` 在相应列表非空时输出同名顶层字段。

`repos_config.<repo>.allow_offline` 仅接受布尔值，默认 `false`。设为 `true` 时，该仓在线照常计数，离线只列入 `offline_skipped_repos`，不冻结其他仓开会话，也不阻止空闲时全局巡检退场。数据校验失败仍计入 `incomplete_repos`。显式目标断网，或所有仓断网且至少一个仓未允许离线时，查询返回退出码 `3`。

## 一致性、只读与零个人配置保证

1. **与 `loop next` 100% 同源**：`loop status --json` 与 `loop next` 共用 `evaluate_all_issues(...)` 折叠与并发名额排队。对于所有非 `已结束` 目标需求，两者输出的 `waiting`、`pending_actions`、`summary.idle` 与 `summary.patrol_needed` 逐条等价。
2. **绝对只读、零写入**：命令不创建或修改任何 Git Issue、评论、标签、PR、本机存储目录或 `write-log.jsonl`。批量查询仅读取一次 `write-log.jsonl`；与 `loop next` 一致，尾部半行残缺自动容错跳过，若 `write-log.jsonl` 中间行损坏则 fail-closed 返回退出码 `1` 并输出错误信息（不输出误导性 JSON，避免缺失本机去重证据后将正常重复回执误报为 `corrupted_record`）。
3. **零个人配置依赖**：最小配置仅需 `{"owner": "<账号>", "repos": ["<owner>/<repo>"]}`，在空或不存在的 `XXN_LOOP_HOME` 下可直接运行。
4. **权限隔离**：仅返回 `assignees` 包含当前 `owner` 且带 `loop` 标签的需求；他人需求或非 `loop` 需求不会出现在列表或 `--issue` 结果中。

### 并发名额与等待原因

个人偏好 `concurrency.max_mainline_sessions` 限制全机主线总数，`max_group_mainline_sessions` 限制每个工程组或未分组单仓的主线数。两项均可单独设置，默认 `null` 表示该层不限。组上限不能超过全机主线上限。

一条主线会话在全机只占一席，在参与仓所属的每个组或独立单仓也各占一席。同组多个仓只算一次。按就绪顺序检查候选，所有相关组和单仓都有余量、全机也有余量时才放行。某组满额时，后面的其他组仍可获得名额。

排队时 `waiting[].on` 为 `会话`，初开和返工重开的单元均为 `pending_open`。`waiting[].why` 按以下顺序说明原因，不新增字段。

| 情况 | `why` 示例 |
| --- | --- |
| 组或单仓已满，列出所有满额项 | `等名额（工程组 A、单仓 team/api 并发已达上限 2/2）` |
| 已启用组上限，只有全机主线已满 | `等名额（全机主线并发已达上限 5/5）` |
| 仅设全机主线上限，或独立的全机跟进池 `max_follow_sessions` 已满 | `等名额` |

## Schema v1 字段说明

### 顶层结构

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | `1`（const） | Schema 主版本号，破坏性变更递增 |
| `owner` | `string` | 当前查询负责人账号 |
| `filter` | `object` | 含 `issue` 和 `include_ended`。指定仓库时附 `repos`，指定工程组时附 `group` |
| `incomplete_repos` | `string[]` | 未能查全、会阻止全局巡检退场的仓库 |
| `offline_skipped_repos` | `string[]` | 允许离线并跳过的仓库，空时省略 |
| `summary` | `object` | 跨需求聚合摘要 |
| `issues` | `IssueStatus[]` | 命中的需求状态数组 |

### `summary`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `incomplete_repos` | `string[]` | 与顶层同名字段一致 |
| `offline_skipped_repos` | `string[]` | 与顶层同名字段一致，空时省略 |
| `total_issues` | `integer >= 0` | `issues` 数组长度 |
| `by_lifecycle` | `object` | 6 个生命周期键的计数映射（键固定齐全） |
| `blocked_issues` | `integer >= 0` | `blocked == true` 的需求数 |
| `waiting_user_issues` | `integer >= 0` | `waiting` 中存在 `on == "用户"` 的需求数 |
| `active_session_count` | `integer >= 0` | 所有目标需求 `active_sessions` 数量之和 |
| `pending_action_count` | `integer >= 0` | 所有目标需求 `pending_actions` 数量之和 |
| `idle` | `boolean` | 无待执行动作、无在跑/待停会话且无待巡检核实（与 `loop next` 同构） |
| `patrol_needed` | `boolean` | 有会话在跑、等巡检核实或存在非 `已结束` 需求有待执行动作（与 `loop next` 同构） |

### `issues[i]`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `issue` | `string` | 规范引用 `<repo>#<number>` |
| `repo` | `string` | 需求主仓 |
| `repos` | `string[]` | 配额核算使用的参与仓，包括当前路线、尚未认领的仓库和未停止简报创建时的历史路线参与仓。忽略大小写，保留首次出现的写法 |
| `number` | `integer >= 1` | Issue 编号 |
| `title` | `string` | Issue 标题 |
| `state` | `"open" \| "closed"` | 平台 Issue 开闭状态 |
| `lifecycle` | `enum` | 6 值之一：`未开工/已停`、`在跑`、`收尾中`、`复盘中`、`被外部关闭`、`已结束` |
| `labels` | `string[]` | 平台当前标签列表 |
| `derived_labels` | `string[]` | 状态机推算的应同步标签（`compute_labels`） |
| `run` | `"on" \| "off" \| null` | 最新运行开关状态；未记过 `run` 时为 `null` |
| `blocked` | `boolean` | 严格等于 `len(blockers) > 0` |
| `blockers` | `Blocker[]` | 当前阻塞原因列表：`{kind, summary, ref}` |
| `plan` | `PlanInfo \| null` | 当前有效路线摘要（含 `version`、`tier`、`review_limit`、`retro`、`follow_group`、`redo`、`ineffective_plans`） |
| `design` | `DesignInfo \| null` | 最新设计摘要（含 `version`、`key`、`hash`、`design_hash`、`te_hash`、`missing`、`baseline_established`、`reconfirm_needed`） |
| `current_unit` | `CurrentUnit \| null` | 当前焦点工作单元（选定优先级见下） |
| `stages` | `StageProgress[]` | 有效路线中各阶段进度：`{id, name, done, current, attempts, redo_cutoff}` |
| `active_sessions` | `ActiveSession[]` | Git 中未记 `stopped` 的在跑/待停会话列表 |
| `waiting` | `WaitingItem[]` | 逐条投影自 `evaluate_all_issues` 的等待项 |
| `pending_actions` | `PendingAction[]` | 逐条投影自 `evaluate_all_issues` 的待执行动作摘要 |
| `unanswered_asks` | `UnansweredAsk[]` | 当前有效未答确认（含 `key`、`fq_key`、`topic`、`stage`、`attempt`、`options`、`recommendation`、`pr`、`head`、`summary`） |
| `open_problems` | `OpenProblem[]` | 仍待处理的问题列表（`待修` 且 `修`，或 `有争议`、`改设计`） |
| `problems_summary` | `ProblemsSummary` | 问题总量、未结数及按 `triage` / `state` 分布 |
| `closed` | `ClosedInfo \| null` | 收尾记录：`{result, reason, at_stage, key}` |
| `history` | `HistorySummary` | 折叠历史统计与已合 PR、跟进摘要 |
| `cost_breakdown` | `CostBreakdown` | 三分账成本（`有效交付` / `审稿返工` / `控制面` + `total`），缺快照或可选字段退回 `"未提供"` |
| `duration_breakdown` | `DurationBreakdown` | 四段耗时拆账（`有效施工` / `审稿返工` / `控制面调度` 含活跃耗时与静默空窗 / `外部 CI 与人工等待`），缺 `active_spans` 退回 `"未提供"` |

### 关键枚举与规则

- **`blockers[].kind`**：
  `corrupted_record`、`external_close`、`host_contradiction`、`reconcile_mismatch`、`merge_evidence`、`stop_fail`、`missing_plan`、`design_missing`、`placeholder_3`、`plan_incomplete`、`host_unavailable`、`design_reconfirm`、`review_limit_locked`、`unit_stuck`、`unrecognized_state`。
- **`current_unit` 选定优先级**：
  1. `lifecycle` 为 `已结束` 或 `收尾中` 时为 `null`。
  2. 存在活跃未结束主线裁决单元（未完成且未失效，或在跑、待停、待用户裁决）时取稳定排序首项（`kind: "ruling"`）。
  3. `lifecycle == "复盘中"` 时取阶段 `6`（`kind: "retro"`）。
  4. 存在未完成修复批次 `3.修-B<k>` 时取按批次号升序首项（`kind: "fix_batch"`）。
  5. 有效路线当前未完成阶段 `current_stage_obj` 非空时取该阶段（`kind: "stage"`）。
  6. 其余情况为 `null`。
- **`current_unit.status`**：
  `pending_open`、`running`、`delivered_unstopped`、`waiting_confirm`、`ready_to_merge`、`blocked`、`done`。
- **`active_sessions[].git_state`**：
  `running`（未交回且未停）、`delivered_unstopped`（已交回但未记 `stopped`）、`inflight_delivered`（回执在途待确认或补账）。
- **`active_sessions[].host_state`**：
  `running`（宿主在跑）、`exited`（宿主已退出）、`missing`（宿主快照可信但无此会话）、`unknown`（宿主会话快照不可用）。
- **`waiting[].on`**：
  `用户`、`搭档`、`会话`、`巡检`。
- **`plan.tier`**：`直行`、`定型`、`实证`。
- **`closed.result`**：`完成`、`暂停`、`放弃`。
- **`history.reopen_count`**：所有工作单元 `max(0, len(attempts) - 1)` 之和。
- **`history.follow.active`**：存在未停跟进会话，或最新 `follow` 开关为 `开始` 且需求未收尾结束时为 `true`。
- **`cost_breakdown`（三分账成本）**：与 `loop retro metrics` 共用 `telemetry_metrics.py` 纯核算逻辑。`有效交付` 覆盖阶段 1/2/4/5 首通及交付单元首通有效会话；`审稿返工` 覆盖 `attempt >= 2` 重开会话、`3.修-B*` 修复批次、`裁决:*` 会话及 `round >= 2` 返工归属；`控制面` 汇总 `issue_scope` 归属该需求的 `partner | scheduler | patrol` 管理会话（含 `by_role` 明细）。任一快照字段缺失或非法被剥离时返回 `"未提供"`，绝不阻断状态查询。
- **`duration_breakdown`（四段耗时拆账）**：`有效施工` 与 `审稿返工` 优先使用去重后的 `active_spans`（`active_seconds`）并保留台账窗口（`ledger_seconds`）；`控制面调度` 对管理会话 `active_spans` 求并集去重得到 `active_seconds`，并与台账调度窗口 `window_seconds` 差集拆出 `silent_idle_seconds` 静默空窗；`外部 CI 与人工等待` 合并人工确认等待与外部 CI 等待区间。

### 复盘样本与检出节点

`loop retro metrics --issue <仓#号> --json` 与 `loop status --issue <仓#号> --json` 保持 `schema_version=1`。同一台账和快照下，两者的 `cost_breakdown`、`duration_breakdown` 内容与字段顺序一致。复盘把它们分别放在 `cost_efficiency` 和 `duration_bottlenecks` 内。覆盖率放在这两个节的 `telemetry_coverage`，不进入状态对象。

每项列出有效数 `valid_count`、总数 `total_count`、按原因计数的 `missing_reasons` 和已知小计 `known_subtotal`。没有有效样本时小计为「未提供」。数值 0 是有效样本。

| 复盘字段 | 分母与小计 |
| --- | --- |
| `cost_efficiency.telemetry_coverage` | `turns`、`tokens`、`cost_usd` 分别以有简报的会话为分母。3 个会话只有 2 个报费用 0 和 1 美元时，费用覆盖 2/3，`missing_cost_usd` 为 1，已知小计 1 美元。缺快照、快照不可信、缺会话分别记录。 |
| `duration_bottlenecks.telemetry_coverage` | 按需求逐项计数，列端到端、有效施工、审稿返工、人工等待、调度窗口、活跃和静默秒数。跨单小计相加各单已知值，跨单管理会话去重后的活跃时间看 `duration_breakdown`。 |
| `quality_defects.ci_first_pass` | 分母为有首次尝试的交付或修复单元。小计为首过数。原 `rate` 仍按有证据单元计算。多单的 `unevidenced_units` 和 `units` 用「仓#号:单元」区分同名单元。 |
| `quality_defects.stage_evaluability` | 分母为首次有效登记的问题编号（PID）数，小计为能确定检出节点的 PID 数。 |

控制面调度的 `seconds` 等于 `active_seconds`。例如窗口 4800 秒，窗口内仅活跃 300 秒，静默空窗为 4500 秒。缺管理会话的 `active_spans` 时，只保留可确认的窗口，活跃和静默均为「未提供」。提问未答或等待时间无法解析时，复盘的 `duration_bottlenecks.human_wait_unknown` 为真，人工等待、调度窗口和静默空窗均为「未提供」。

在 `review_containment_balance.over_containment_signals` 中，`detection_stage_pids` 按首次检出节点列 PID，`detection_stage_counts` 列数量。多单给 PID 加「仓#号:」前缀。先核实是否在主干落盘之后，再看阶段与基线证据。

- `after_baseline_merge` 包括阶段 4 验证检出及其余仅有需求基线合入顺序证据的问题。
- `pre_mainline_merge` 表示阶段 5 上线准备期间检出。无 PID 的阶段 4/5 主干冲突只计入 `pre_mainline_conflict_event_count`。
- `post_mainline_escape` 要求首次检出晚于已核实的主干落盘，或晚于要求主干落盘且无证据错误的完成关单。单单 `mainline_anchor_status` 为 `verified`、`not_applicable` 或 `missing`，多单按需求列出。无需主干落盘的完成关单不能证明上线。
- `unknown_stage` 表示缺少节点证据。它不计入漏网总数。

`post_merge_escape_count` 只计主干后逃逸。`pre_mainline_defect_count` 合计前两组中未计入阶段 4 的问题。`total_escaped_defects` 为阶段 4、其余主干前和主干后三项之和。`quality_defects.stage5_escape_count` 沿用阶段 5 开始以来的检出口径，不能当作线上逃逸数。

### 群跟进接手证据

`history.follow.active` 反映台账开关和未停简报。工作台另从 `loop desktop observe` 顶层 `follow[完整需求号]` 读取 `requested_mode`、`actual_mode`、`state`、`reason`、`attempt`。`observation.follow` 仍是占用量。旧数据缺方式或身份时不推测已接手。

H6 的 `sessions[完整简报键]` 可带 `follow_mode`（`native` 或 `external`）及 `fq_claim_id`。可信且新鲜、运行中、唯一匹配本轮方式和有效根认领才显示已接手。工作台不展示认领号。后台定时计入运行中，外部退出须原键明确 `exited` 且无后台任务。

### H6 会话快照的词元口径

每个会话优先采用顶层非负整数 `tokens`。缺少有效总数时，按 `total_tokens = input_tokens + output_tokens` 计算。
`input_tokens` 已包含缓存读取和写入（`cache_read_tokens`、`cache_write_tokens`），`output_tokens` 已包含推理（`reasoning_tokens`）。这些明细单独展示，不重复相加。
若生产方分拆统计缓存或推理，或另有总数口径，必须在会话顶层提供非负整数 `tokens`。
部分会话缺少有效总数时，成本桶的 `total_tokens` 显示“未提供”。复盘的 `cost_efficiency.tokens` 列出已覆盖会话的合计和覆盖率。

## 输出示例

```json
{
  "schema_version": 1,
  "owner": "alice",
  "filter": {
    "issue": "team/api#1",
    "include_ended": false
  },
  "incomplete_repos": [],
  "summary": {
    "incomplete_repos": [],
    "total_issues": 1,
    "by_lifecycle": {
      "未开工/已停": 0,
      "在跑": 1,
      "收尾中": 0,
      "复盘中": 0,
      "被外部关闭": 0,
      "已结束": 0
    },
    "blocked_issues": 0,
    "waiting_user_issues": 0,
    "active_session_count": 1,
    "pending_action_count": 0,
    "idle": false,
    "patrol_needed": true
  },
  "issues": [
    {
      "issue": "team/api#1",
      "repo": "team/api",
      "repos": ["team/api"],
      "number": 1,
      "title": "导出功能",
      "state": "open",
      "lifecycle": "在跑",
      "labels": ["loop"],
      "derived_labels": ["loop", "loop:阶段交付"],
      "run": "on",
      "blocked": false,
      "blockers": [],
      "plan": {
        "version": 1,
        "tier": "定型",
        "review_limit": 2,
        "retro": false,
        "follow_group": "",
        "redo": [],
        "ineffective_plans": []
      },
      "design": {
        "version": 1,
        "key": "design:v1",
        "hash": "d1111111t1111111",
        "design_hash": "d1111111",
        "te_hash": "t1111111",
        "missing": [],
        "baseline_established": false,
        "reconfirm_needed": []
      },
      "current_unit": {
        "id": "3.1",
        "name": "交付 1",
        "kind": "stage",
        "attempt": 1,
        "status": "running",
        "branch": "loopwork/team+api-1-3.1-r1",
        "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api/",
        "brief_key": "brief:3.1#1",
        "fq_brief_key": "team/api#1:brief:3.1#1",
        "design_invalidated": false,
        "review_limit_locked": false
      },
      "stages": [
        {
          "id": "3.1",
          "name": "交付 1",
          "done": false,
          "current": true,
          "attempts": 1,
          "redo_cutoff": false
        }
      ],
      "active_sessions": [
        {
          "unit": "3.1",
          "attempt": 1,
          "session": "阶段",
          "brief_key": "brief:3.1#1",
          "fq_brief_key": "team/api#1:brief:3.1#1",
          "git_state": "running",
          "host_state": "running",
          "stop_fail": false,
          "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api/",
          "branch": "loopwork/team+api-1-3.1-r1"
        }
      ],
      "waiting": [
        {
          "on": "会话",
          "unit": "3.1",
          "attempt": 1,
          "ref": "team/api#1:brief:3.1#1",
          "why": null,
          "ask": null,
          "brief": "brief:3.1#1",
          "session": "阶段"
        }
      ],
      "pending_actions": [],
      "unanswered_asks": [],
      "open_problems": [],
      "problems_summary": {
        "total": 0,
        "open": 0,
        "by_triage": {"修": 0, "不修": 0, "有争议": 0, "改设计": 0},
        "by_state": {"待修": 0, "已修": 0, "已复测": 0, "关闭": 0}
      },
      "closed": null,
      "history": {
        "total_records": 4,
        "voided_comments": 0,
        "design_versions": 1,
        "plan_versions": 1,
        "redo_units": [],
        "unit_attempts_total": 1,
        "reopen_count": 0,
        "review_rounds": 0,
        "review_blocking_rounds": 0,
        "rulings_count": 0,
        "merge_failures_count": 0,
        "patrol_findings_count": 0,
        "merged_prs": [],
        "follow": {
          "active": false,
          "group": "",
          "summaries_count": 0,
          "commitments_count": 0
        }
      }
    }
  ]
}
```
