---
name: xxn-lite-loop
description: 用一句话启动一个需求，通过 GitHub 或 GitLab 需求单、结构化评论记录、角色隔离会话与独立审稿推进到交付。支持单仓与多仓，以及直行、定型、实证三档，零个人配置即可运行。
---

# xxn-lite-loop (v4.0.0)

你说需求、拍板范围与确认点；`loop` 脚本负责状态折算、守门拦截、双向对账与原子合入；角色会话在独立工作目录中完成设计、开发、审稿、验证、跟进与复盘。GitHub 或 GitLab 上的需求单正文与结构化评论是唯一事实来源。

## 启动协议（每次在仓库里启动先做这一步）

1. 运行只读命令 `loop help --json`（指定其他仓或多仓检查时加 `--repo-dir <仓库路径>`，即 `loop help --repo-dir <仓库路径> --json`）。
   - 提示找不到 `loop` 命令：按同目录 `README.md` 的“让 Agent 帮你装”完成安装后再继续。
   - 退出码非 0：把错误原文和其中的“下一步”转告用户，不猜测状态；需要接入仓库时可改跑离线只读预览 `loop init --dry-run --json`（若刚用 `--repo-dir <仓库路径>` 指定了目标仓，继续带上相同路径：`loop init --dry-run --json --repo-dir <仓库路径>`），它不读平台。
2. 按返回的 `entry_mode` 分支：
   - `bootstrap_machine`：按 `README.md`“让 Agent 帮你装”的第 3 到 6 步完成本机初始化。
   - `onboard_repo`：运行 `loop init --dry-run --json`（若第 1 步用了 `--repo-dir <仓库路径>` 指定目标仓，继续带上与 `onboarding.repo.repo_dir` 一致的路径：`loop init --dry-run --json --repo-dir <仓库路径>`）；只问 `needs_answers` 里列出的问题；带上答案再预览一次，把 `registration` 的变化讲给用户，用户确认后执行 `confirm_argv`。
   - `attend_work`：先按 `recommendations` 处理等用户拍板或卡住的需求；用户本轮另提新需求时，先用一句话说明待办，再承接新需求。
   - `fast_lane`：用户已经给出一句话需求，直接承接，不复述状态、不走向导；用户没给需求，只展示一次 `plain_summary` 和第一条搭档话术。
3. `pending_setup` 不为空时，在本轮回复末尾提醒一次，不阻塞当前事项。
4. 消费 `update_summary`（由 `loop help --json` 本地只读、零网络、零写入返回），不阻塞当前事项：
   - 当 `update_summary.update_available` 为 `true` 时，在本轮回复末尾用一句话提醒有新版本（对照 `current_version` 与 `latest_version`），告知用户可运行 `loop-install --changelog` 查看发布内容，或运行 `loop-install --upgrade --dry-run` 预览升级。
   - 当 `update_summary.skill_drifts` 中存在 `status` 为 `drift` 或 `missing` 的目录项时，提醒对应技能目录与当前命令行版本不一致（或缺失），可运行 `loop-install --target <目录>` 同步技能。
   - 当用户追问新版发布内容或更新日志时，运行 `loop-install --changelog`（按需加 `--from <旧版本> --to <新版本>`、`--offline` 或 `--json`）读取真实发布说明后转述，不凭空编造改动。

## 三层角色运转闭环（搭档 → 调度 / 巡检）

1. **轻入口、职责切分与先落账再唤醒**：用户只与搭档对话（遵循 `methods/partner.md`：未定做前先只读预览与轻触探，涉大段源码调研派一次性只读调研子任务回收精简摘要，绝不建单、不写平台记录、不唤醒调度或巡检；已立项定型/实证需求由搭档厘清业务目标与边界后建单，深度可行性、波及面与风险核验交由阶段 1 按 `models.intake` 兜底 `models.stage` 执行并沉淀台账，直行小需求轻触探后直接起草进入交付；对客一律大白话，禁倒内部记录 key、哈希摘要与内部字段代号；合主干前提供清晰差异预览）。搭档在已登记业务仓主检出目录完成落账（`new`、`design`、`record` 加 `--json`、`reask`、`ask-downgrade`、`void` 加 `--json`、`close`、`merge --mainline`、`sync --adopt-log`，或启动诊断 `loop help --json`）后，按返回对象中的 `wakeup.scheduler` 与 `wakeup.patrol`（未配或单字符串模型时固定 6 字段：`needed`、`reason`、`model`、`title`、`run_dir`、`first_message`；配置模型候选池时 `model` 填入首项并加性透传第 7 字段 `model_candidates`，内嵌事件锚点 `<仓#号>:<记录键>` 及 `interval_minutes`）决定是否唤醒。重复落账返回 `已存在` 时同样透出 `needed=true`，便于补唤醒。
2. **逐角色接单核对与非阻塞收轮**：对 `wakeup.scheduler` 与 `wakeup.patrol` 各自独立核查——真正在跑则投递带事件锚点的消息并核实已开始新一轮推进；无在跑、已退场或未接单则在 `run_dir` 按 `title`、`first_message` 与模型规则新拉起对应角色会话（无候选池时应用 `model`，为 `null` 沿用当前默认，绝不借用 `models.stage` 或子阶段槽位；携带 `model_candidates` 时，按用途说明 `use` 明显匹配优先，否则按列表顺位首选 `model`，所选不可用或额度耗尽按池内剩余顺位降级且严禁越权调用池外模型，全池不可用则停止拉起并告知用户）；仅重跑全局只读确认 `patrol_needed=false` 才可省略或撤销巡检。搭档核实接单后立即收轮回复用户，严禁短超时同步等调度或越级轮询单元。
3. **调度异步主循环、12 个外环槽位与 1 个可选内环槽位**：`models.subagent` 仅供本机承接、规划、交付和修复的子代理使用。调度会话遵循 `methods/scheduler.md`（零个人配置时同时由调度唤醒 `first_message` 自包含模型与候选池规则），每次唤醒先执行全仓 `loop next --json` 排干全部即时可做动作；开会话动作按阶段子阶段槽位（`intake`/`planning`/`delivery`/`verification`/`release`，未配整槽回退 `stage`）与非阶段独立槽位（`fix`/`ruling`/`follow`/`retro`，严格零回退 `stage`）返回 `model` 及条件性 `model_candidates`。启动独立顶层单元会话时无候选池则应用 `model`（空值沿用默认），有 `model_candidates` 则优先匹配带 `use` 且与当前卡点/阶段/任务语义明显匹配的候选、否则按顺位首选 `model`、不可用或耗尽按池内剩余顺位降级、严禁越权调用池外模型、全池不可用则停止启动并告知搭档；交付、修复单元在独立 worktree 中工作并统一以 `git push origin HEAD:refs/heads/loopwork/...` 推送，非代码单元按 `workspace_mode=light` 轻量认领、无需新建工作树或分支；启动后休眠等待异步完成回调与门铃事件（严禁短超时循环死等），单元交回后发单行结构化门铃即停手等调度关会。
4. **巡检分层探测与仅按全仓结果退场**：巡检会话遵循 `methods/patrol.md` 分层能力探测（有脚本跑脚本 → 有数据源读数据源 → 有会话读会话 → 零数据源按台账超期提醒 `unverified_session_stale`），优先 0-token 预筛并严守 `patrol.interval_minutes`（默认 15 分钟）；只读三态能力探测、挂载引导与外部预筛契约见 `loop doctor`、`loop patrol --dry-run` 与 `loop patrol --help`。调度与巡检只允许依据**全仓扫描结果**退场，单需求过滤不得触发退场：调度在全仓 `loop next --json` 返回 `idle=true` 复查一次仍无待办和在途会话后，若本轮 0 条状态变更且待用户确认项无变化则静默退场，否则向搭档发单次结构化业务汇总退场；巡检在全仓 `loop patrol` 返回 `patrol_should_stop=true` 复查一次后移交 `partner_handoff_user_waits` 并自行退场。
5. **随手体感摩擦收录与闭环清理重整**：推进中途用户随口反馈流程或体验摩擦点时，搭档直接追加记录到本机 `<loop_home>/state/retro-notes.md`（写明时间、全限定需求号 `<仓#号>`、环节与现象），不调用平台写接口、不污染需求单、不打断当前推进；阶段 6 复盘通过只读 `loop retro notes --issue <仓#号> --json` 合并盘点，复盘后由搭档或终端通过 `loop retro notes --apply`（支持行内 `[x]`/`[已处理]`/`[已转单: <ref>]`/`[不处理]` 及 `--resolve-id`/`--track-id <id>=<ref>`/`--wontfix-id`）整条移除已闭环项并去重重整剩余活清单。

## 三档与适用边界

| 档位 | 适用场景 | 核心特征 |
| --- | --- | --- |
| **直行** | 范围清晰、风险可控的单需求 | 精简确认节点，按既定测试期望快速交付 |
| **定型** | 需要方案设计、多阶段拆解或跨仓协作 | 默认确认需求设计（含测试期望）、进入环境验证和合并主分支，关闭复盘，评审上限 2 轮 |
| **实证** | 关键架构、高不确定性或需对抗实测验证 | 从严门禁、强化实跑证据与独立审查 |

## 常用入口与命令

运行时采用纯 Python 标准库并通过 `uv` 打包安装为全局 `loop` 命令（不依赖系统 `python3`，无需提前编写个人配置）：

| 你想做什么 | 运行命令或入口 |
| --- | --- |
| 体检本机环境与平台 CLI | `loop doctor --format text` |
| 首次初始化或引导接入新仓库 | `loop init`（先预览可用 `loop init --dry-run`，按 `needs_answers` 补齐答案并确认后写配置） |
| 查看或校验分层配置 | `loop config show` / `loop config check` / `loop config template` |
| 不知下一步或排障求助 | `loop help`（或调用随包只读向导技能 `xxn-lite-loop-help`） |
| 查看版本、检查更新或查看发布内容 | `loop --version` / `loop-install --check` / `loop-install --changelog` |
| 同步技能目录或原地升级工具 | `loop-install --dry-run` / `loop-install` / `loop-install --upgrade --dry-run` |
| 查看需求状态与待执行动作 | `loop status --json` / `loop next --json` |
| 获取内置方法论正文与辅助技能路径 | `loop help --method <名称> --bundle` / `loop help --method <名称>` / `loop help --skills` / `loop help --skill <名称>` |
| 获取本机守门 Hook 脚本路径与协议说明 | `loop guard --print-hook-paths` / `loop guard --help` |
| 交付/修复会话受控开 PR 或幂等复用 | `loop pr create --brief <简报key> --title <标题>` |
| 模板查看与设计/简报校验 | `loop template <design\|brief\|receipt\|ruling\|bell\|plan\|confirm\|retro\|follow>` / `loop design-check --file <路径>` |
| 需求复盘指标、笔记清理、校验与出仓脱敏 | `loop retro metrics` / `loop retro notes` / `loop retro notes --apply` / `loop retro validate --file <路径>` / `loop retro redact --file <路径>` |

## 主链路高频写命令与必填字段速查

仅凭以下公开入口与各子命令 `--help`（如 `loop record --help`、`loop receipt --help`、`loop merge --help`、`loop close --help`）即可走通完整需求闭环：

1. **建单（搭档）**：`loop new --repo <owner/repo> --title <标题> --file <设计或说明.md> --json`（6 节设计模板见 `loop template design`）。
2. **记推进路线（搭档）**：`loop record plan --issue <仓#号> --file <plan.md> --json`（`--file` 同时支持 YAML frontmatter 与纯 JSON；必填 `version`、`stages` 每项含 `id`/`name`/`task`/`done_when`，有 `tier` 且零个人偏好时自动套用档位预设，无 `tier` 时必填 `gates`；离线校验 `loop template plan --validate --file <plan.md>`）。
3. **更新需求设计（搭档）**：`loop design --issue <仓#号> --file <design.md> --json`（离线校验 `loop design-check --file <design.md>`；阶段 1 在回执正文交回可行性、范围与风险，阶段 2 单元会话通过 `loop receipt --brief <简报key> --file <回执.md> --design-file <design.md>` 随回执提交）。
4. **需求开工与暂停（搭档）**：`loop record run --issue <仓#号> --file <run.json> --json`（可选追加 `--body <说明>` 覆盖正文，但必填字段 `state` 须通过 `--file` 传入，仅支持 `on` / `off`）：
   - 开工纯 JSON：`{"state": "on", "body": "确认路线，开始推进"}`（或 YAML frontmatter `---` 块内写 `state: on`）；
   - 暂停纯 JSON：`{"state": "off", "body": "暂停推进"}`（或 YAML frontmatter `---` 块内写 `state: off`）。
5. **调度查动作、写简报与停会话（调度）**：`loop next --json` → `loop brief --action <动作key> --json`（交付/修复自动准备 `loop/*` 基线分支）；提问/自动确认/门铃/停跟用 `loop record <ask|confirm|bell|follow> --action <动作key> --json`；停会用 `loop stop --action <动作key> --json`。
6. **单元认领（单元会话）**：交付/修复在基于远端 `loop/*` 基线创建的独立 Git linked worktree 内执行 `loop claim --brief <简报key> --json`（多仓附加仓加 `--join <根claim_id>`）；非代码单元轻量认领执行 `loop claim --brief <简报key> --mode light --json`；已停简报释放用 `loop claim --release --brief <简报key> --json`。
7. **交付推送、受控开 PR、非作者独立实证与交回执（单元会话）**：
   - 先推送干活分支 `git push origin HEAD:refs/heads/loopwork/...`，再执行 `loop pr create --brief <简报key> --title <标题> --json`（可加 `--body <正文>` 或 `--body-file <工作目录内文件>`，严禁直调平台建 PR 命令）；完成本地快检与非作者独立实证验收后即可交回，勿在交付/修复会话内同步等待远端 PR CI（远端 required CI 门禁由调度合进基线时校验）；
   - 无独立审稿写子命令：交付（`3.x`）与修复（`3.修-B<k>`）须把逐轮非作者独立实证验收（及高危按需深审）结论写入回执 frontmatter 的 `reviews` 列表（每轮必填 `round` 从 1 递增、`pass` 布尔、`blocking` 非负整数、`summary`），随 `loop receipt --brief <简报key> --file <回执.md> --json` 一次原子落盘（worktree 单元认领后自动绑定，亦可显式传 `--claim '<认领ID>'`；非代码轻量认领单元须显式传 `--claim '<认领ID>'`）；
   - 回执其余核心字段：`status`（`完成`/`卡住`/`待确认`）、`checks`（交完成必填且全部 `ok: true` 覆盖简报 `done_when`）、修复批次必填 `fixes`、阶段 4 必填 `result`（有问题时附 `problems`）；**交付/修复回执记录的 `delivery_pr`（`{pr, head}`）由回执提交命令自动读取平台 PR 填充，严禁在回执文件中手写 `delivery_pr` 或 `by`**（交回前离线校验 `loop template receipt --validate --brief <简报key> --file <回执.md>`）；裁决单元用 `loop ruling --brief <简报key> --claim '<认领ID>' --file <裁决.md> --json`（必填 `outcome`、`instructions`）。
8. **确认答复与合并（搭档 / 调度）**：
   - 确认答复：`loop record confirm --issue <仓#号> --key <confirm键> --refs <ask本地键> --file <confirm.md> --json`（模板 `loop template confirm`；受控代合主干须写 `decision: 同意`、`delegate_merge: true` 及与提问完全一致的 `targets`）；
   - 阶段 PR 合进 `loop/*` 基线（仅调度）：`loop merge --action <动作key> --merge-method <merge|squash|rebase> --json`；
   - 受控合进主干默认分支（搭档/调度，与 `--action` 互斥）：`loop merge --mainline --issue <仓#号> --repo <owner/repo> --pr <PR号> --merge-method <merge|squash|rebase> --json`（`--repo`/`--pr`/`--merge-method` 按需选传）。
9. **一键关单 / 串联收尾（搭档 / 调度）**：`loop close --issue <仓#号> --result <完成|暂停|放弃> --reason <原因> --all-steps --json`（单锁串联执行表 A4 全步骤，中断后可原样幂等重跑；调度按动作逐步执行用 `loop close --action <动作key> --json`）。

## 宿主中立外部协议示例

- 外部定时器可运行 `loop patrol --dry-run --prescreen --json`。无 Webhook 时，巡检会话每轮先运行同一命令。返回 `10` 静默待命，`0` 唤醒执行正式 `loop patrol`，`1` 降级执行常规巡检。未配置宿主快照时按台账和提醒预筛，已配置的快照不可信时返回 `1`。仅预筛更新 `<loop_home>/state/patrol-prescreen-state.json`，冷却期为巡检间隔且至少 15 分钟，`--force` 强制唤醒。可在巡检目录、已登记主检出或 Loop 根目录外非工作树目录执行。
- 宿主桥接命令可用字符串或配置文件参数列表。`loop doctor --json` 仅静态检查可执行文件。停机时，`--host-terminate-cmd` 优先于 `XXN_LOOP_HOST_TERMINATE_CMD` 和 `.loop-config.json` 的 `host_terminate_cmd`。快照过旧或不完整（含 `scan_scope` 为 `first_line_only` 或 `partial`）时，按 `XXN_LOOP_HOST_REFRESH_CMD` 优先于 `host_refresh_cmd` 选取刷新命令，执行一次并重读同一快照文件。仍不可采信则保留认领。
- **`--host-sessions` 中性会话快照（全局选项，须写在子命令之前）**：`loop --host-sessions <快照.json> help --json` 或 `loop --host-sessions <快照.json> patrol --dry-run`（也可经环境变量 `XXN_LOOP_HOST_SESSIONS` 指定）。`updated_at` 须带时区且未超 `max_age_seconds`，`sessions` 键为全限定简报 key，`state` 仅取 `running` 或 `exited`：

```json
{
  "v": 1,
  "trusted": true,
  "updated_at": "2026-12-01T10:15:00+08:00",
  "max_age_seconds": 300,
  "sessions": {
    "owner/repo#1:brief:3.1#1": {
      "state": "running",
      "last_activity_at": "2026-12-01T10:15:00+08:00"
    }
  }
}
```

- **打包守门 Hook（`hooks/loop-guard.sh` / `hooks/loop-guard.ps1`）宿主中立 stdin JSON 协议**：运行 `loop guard --print-hook-paths` 获取脚本路径后，按协议通过 stdin 传入 JSON（详情见 `loop guard --help`）：
  - `exit-code` 协议（`--protocol exit-code`，退出码 `0` 放行且 stdout 洁净、`2` 拦截）：

```json
{"hook_event_name": "PreToolUse", "tool_name": "shell", "cwd": "/path/to/managed/dir", "tool_input": {"command": "git push --force origin main"}}
```

  - `decision-json` 协议与外仓 `workspacePaths` 零 Python 快路径（`--protocol decision-json`，退出码 `0` 且 stdout 输出 `{"decision":"allow"}` 或 `{"decision":"deny","reason":"..."}`；当 `cwd` 与 `workspacePaths` 均在 Loop 根目录外非认领目录且无 `session_root` 时，薄壳不启动 Python 直接放行）：

```json
{"hookEventName": "pre_tool_use", "workspacePaths": ["/path/to/outside-repo"], "toolCall": {"name": "shell", "args": {"CommandLine": "git status", "Cwd": "/path/to/outside-repo"}}}
```

## 规则优先级与方法论

规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。

- 上半段或全篇标注的 Loop 硬协议不可覆盖。全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准。交付和修复不盯远端 PR CI、不私自合 PR。子代理不写 Git，内部升级不代替独立裁决。按模板保留结构标题，工作树不留未提交的临时清单。
- 工程规范以仓根 `AGENTS.md` 和 `.xxn-loop/preferences.yaml` 为准。已安装本地完整工程方法论或辅助技能时，下半段默认内环实践自动让位，无需重复执行。未配置时直接按默认步骤执行，用 `loop help --skill <技能名>` 查随包技能。个人 `<loop_home>/skills/<名称>/SKILL.md` 仍可覆盖同名辅助技能。
- 开工先运行 `loop help --method <名称> --bundle` 加载随包 `common.md`、`<名称>.md` 和已有的仓库与个人 `hints.md`。提示词仅作提醒，冲突时让位。共享简报不内联正文。单查用 `loop help --method <名称>`。`loop doctor` 与 `loop config check` 提醒迁移已忽略的旧 `<loop_home>/methods/` 文件。
- 跨单复盘须按 `preferences.yaml` 的 `models.retro` 新开独立顶层复盘会话，禁止搭档在当前窗口派子任务代跑。第一步只读盘点，汇报后停步等待用户逐项确认。
- 内置 13 份默认方法论。调度、巡检、跟进全篇为硬协议，其余 10 份分为硬协议与默认内环实践。
  - 通用与顶层角色：`common.md`（通用）、`partner.md`（搭档）、`scheduler.md`（调度）、`patrol.md`（巡检）。
  - 阶段与专职单元：`intake.md`（需求承接）、`planning.md`（需求规划）、`delivery.md`（阶段交付）、`fix.md`（修复）、`verification.md`（环境验证）、`release.md`（上线准备）、`retro.md`（采集分析复盘）、`ruling.md`（裁决）、`follow.md`（跟进）。

## 五条不可关闭底线

1. **无测试期望禁进阶段交付**：需求设计缺少测试期望或未覆盖全部验收标准时，一律禁止进入阶段交付。
2. **Git 写操作只走 `loop` 脚本**：需求单、评论、标签、PR/MR 合入与关单均经受控命令落账并受 `loop guard` 守门拦截，禁止绕过直调平台写接口。
3. **先记账再推进**：除合进基线与结束会话须先执行并核实远端/宿主状态再记账外，其余推进动作先写入 Git 记录再执行。
4. **简报与回执验真**：工作会话须按简报完成判定提供真实通过证据且经独立审稿零阻塞方可交回，禁止自审自放行。
5. **设计或测试期望变更必须重确认**：基准确认通过后，设计主体或测试期望摘要变更必须停旧会话并重新确认，未合入基线的旧尝试一律作废。
