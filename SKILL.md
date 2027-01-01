---
name: xxn-lite-loop
  # 安装器通过下行识别技能版本，发布时与包版本同步。
  # xxn-lite-loop (v4.5.1)
description: 用一句话启动一个需求，通过 GitHub 或 GitLab 需求单、结构化评论记录、角色隔离会话与独立审稿推进到交付。支持单仓与多仓，以及直行、定型、实证三档，零个人配置即可运行。
---

# xxn-lite-loop

你说需求、拍板范围与确认点；`loop` 脚本负责状态折算、守门拦截、双向对账与原子合入；角色会话在独立工作目录中完成设计、开发、审稿、验证、跟进与复盘。GitHub 或 GitLab 上的需求单正文与结构化评论是唯一事实来源。

## 启动协议（每次在仓库里启动先做这一步）

1. 运行只读命令 `loop help --json`（指定其他仓或多仓检查时加 `--repo-dir <仓库路径>`，即 `loop help --repo-dir <仓库路径> --json`）。
   - 提示找不到 `loop` 命令：按同目录 `README.md` 的“让 Agent 帮你装”完成安装后再继续。
   - 退出码非 0：把错误原文和其中的“下一步”转告用户，不猜测状态；需要接入仓库时可改跑只读预览 `loop init --dry-run --json`（若刚用 `--repo-dir <仓库路径>` 指定了目标仓，继续带上相同路径：`loop init --dry-run --json --repo-dir <仓库路径>`）。离线可先看本地扫描结果。接入预览可能只读探测目标账号与 CI，探测不全按提示补答。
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

1. **搭档先落账再唤醒**。按 `methods/partner.md` 先只读预览与轻触探，承接改动前先按 `common.md` 判断是否命中「免走 Loop（搭档直改）」边界（命中可免建单直接或派轻执行子任务走独立分支/工作树 + 本地快检 + 轻复核 + 单个普通 PR 进主干过 CI 交付，超界或拿不准转标准 Loop 建单）。需要大量源码调查时，用只读子任务收回摘要。用户尚未决定开工时，不建单、不写平台、不叫醒后台。立项后讲清业务目标和边界，定型或实证的深度可行性、波及面与风险交阶段 1（`models.intake`，兜底 `models.stage`）核实。已有充分规格或调查可直入阶段 2。直行小需求可直接起草交付。用大白话汇报影响与选择，不展示内部键、哈希或字段代号。
   - 在已登记主检出落账。`new`、`design`、`reask`、`ask-downgrade`、`sync --adopt-log` 默认输出 JSON，`record`、`void`、`close`、`merge --mainline` 加 `--json` 取结构化结果。启动诊断用 `loop help --json`。
   - 分别读取 `wakeup.scheduler` 与 `wakeup.patrol` 的 `needed`、`reason`、`model`、`title`、`run_dir`、`first_message`。配置候选池时 `model` 为首项，另有 `model_candidates`。保留首消息中的事件锚点 `<仓#号>:<记录键>` 和巡检周期 `interval_minutes`。重复落账返回「已存在」也要检查 `needed=true`。
2. **逐角色核实接单**。在跑的会话投递带锚点的消息，核实已开始新一轮。无在跑、已退场或未接单，在 `run_dir` 按 `title` 和 `first_message` 拉起。仅重查全局状态确认 `patrol_needed=false` 才可省略或撤销巡检。接单后搭档即回复用户，不短超时等调度，不越级轮询单元。
   - 唤醒和派工共用候选规则。无池按 `model`，空值沿用宿主默认。有池优先匹配用途说明 `use`，无明显匹配按顺位首选，遇不可用或额度耗尽按池内剩余顺位降级，严禁越权调用池外模型。全池不可用则停止启动，调度告知搭档，搭档告知用户。
3. **调度异步推进**。按 `methods/scheduler.md` 运行 `loop next --json`，只处理指定范围内的即时动作。原样投递标准简报，独立启动顶层会话。交付、修复单元在独立 worktree 中工作，非代码单元按 `workspace_mode=light` 轻量认领，无需新建工作树或分支。客户端不能自动跨窗口编排时，可由用户在对应目录开新窗口，原样粘贴简报并转回门铃。零个人配置即可接力，指定模型时只用当前客户端支持的标识。排完动作休眠等回调或门铃。单元交回后发单行结构化门铃即停手，等调度关会。
   - 12 个外环槽位中，`intake`、`planning`、`delivery`、`verification`、`release` 未配时整槽回退 `stage`。`fix`、`ruling`、`follow`、`retro`、`scheduler`、`patrol` 各自独立，不借用阶段模型。可选内环槽位 `models.subagent` 仅供本机承接、规划、交付和修复的子代理使用。
4. **巡检与退场**。按 `methods/patrol.md` 依次找脚本、数据源、真实会话。零数据源只按台账提醒 `unverified_session_stale`。优先 0-token 预筛，遵守 `patrol.interval_minutes`（默认 15 分钟）。能力三态、挂载与预筛见 `loop doctor`、`loop patrol --dry-run` 和 `loop patrol --help`。
   - 退场与旧窗自停：按 `--issue` 过滤不得退场，过滤结果不得用于全仓退场或影响其他组。调度在全仓（或专职 `--group`/`--repo` 同范围）`loop next --json` 返回 `idle=true` 后复查一次，仍无本范围待办和在途会话，本轮 0 条状态变更且待用户确认项无变化则静默退场，否则向搭档发单次结构化业务汇总并自行退场（不动其他组）。
   - 巡检在全仓扫描返回 `patrol_should_stop=true` 后复查一次，确认无活跃会话和待办才移交 `partner_handoff_user_waits`、卸载全局预筛并停用自身定时唤醒后退场；专职 `--group`/`--repo` 巡检同范围确认无活跃会话、待办与 `incomplete_repos` 后仅卸载本范围预筛并停删绑定自身窗口的定时唤醒后自行退场（不动全局或其他组定时器）。换窗交接须先卸载旧窗预筛并停删旧窗定时，新窗须新建自身定时（严禁复用旧窗定时或 Webhook）；已冻结或已退场的旧窗若再被唤醒，必须当场主动停删自身定时并确认卸载对应预筛彻底下线，严禁仅口头回复后继续空转。
   - 搭档、调度、巡检遇上下文或轮数阈值提醒时，核实台账，交接在途摘要、范围和待办。新窗口从台账续接，关闭原窗口。停会、合入基线或关单时按条件自动回收已释放的干净工作树及闲置本地工作分支。有未提交文件或无法核实的本地提交时保留现场，查看 `worktree_warning`。
5. **随手记录与增量复盘**。搭档用 `loop retro notes --add "<环节与现象>" --dimension 流程/方法论 --issue <仓#号>` 追加到本机 `<loop_home>/state/retro-notes.md`。维度可选 `工程/引擎`、`流程/方法论`、`个人/配置`。不中断工作，不写需求单。阶段 6 用 `loop retro notes --issue <仓#号> --json` 盘点。
   - 批量运行 `loop retro metrics --all-ended --since-watermark --json`。成本三分账为有效交付、审稿返工、控制面。四段耗时为有效施工、审稿返工、控制面调度（区分活跃与静默空窗）、外部 CI 与人工等待。无数据标未提供。按首次检出区分基线后、主干前、主干后和未知。仅主干后计线上逃逸。列有效数/总数、缺失原因与已知小计。
   - 用户逐项确认后由搭档或终端落地。用 `loop retro notes` 预览，按 `--resolve-id`、`--track-id <id>=<ref>`、`--wontfix-id` 或行内 `[x]`、`[已处理]`、`[已转单: <ref>]`、`[不处理]` 标记，以同一选择加 `--apply` 清理闭环项并去重。单独用 `loop retro notes --set-watermark <仓#号> --pending-issue <在途仓#号>` 保存每仓上限，逐个保留在途低号，再回读增量。
   - 拟出仓草案用 `loop retro redact --check --file <草案> --issue <仓#号> --repo-dir <仓路径>` 覆盖所有来源，零命中且用户逐字过目后，按 `loop retro apply --plan <计划> --dry-run` 的审批模板逐项授权，再用 `loop retro apply --plan <计划> --approval <审批单>` 执行。

### 搭档代拍板与代裁决

1. 显式授权。默认等用户确认，授权须指定单号或批次。
2. 可代与禁代。仅在目标与验收不变时确认设计或裁决技术、流程事项。产品方向、核心范围、不可逆外部影响、恢复用户暂停的外部需求及未决高危安全或数据一致性分歧交用户决定。代合另行授权。
3. 分级把关。复用实测与审稿证据，默认单路独立精审。有实质争议、高危分歧或拿不准才请第二路核查争议点。
4. 最小修正。局部契约缺口不影响架构时，修订设计后按规则确认。
5. 透明留痕。确认或裁决记录写明授权、复核、修订和未触红线的依据，向用户说明结果与风险。

## 三档与适用边界

入单前先按「免走 Loop」分流；同中「免走 Loop」与「直行」一律归「直行」，同中「定型」与「实证」归「实证」。直改中途发现范围扩大、触及高危面或用户明确要求留账时，立刻停手转入标准 Loop 按三档判据建单。

| 档位 | 适用场景 | 核心特征 |
| --- | --- | --- |
| **免走 Loop（搭档直改）** | 单仓、零高危面、不改核心业务规则/对外契约/数据模型、体量一眼看完且零歧义（纯文档/方法论/提示词/文案/错别字/版本号发版/显而易见单点小修） | 不建单、不唤调度巡检；仍须独立分支/工作树 → 本地快检 + 至少一次轻复核 → 单个普通 PR 进主干过远端 CI 按精确提交合入，不裸推主干 |
| **直行** | 范围清晰、风险可控的单需求 | 精简确认节点，按既定测试期望快速交付 |
| **定型** | 需要方案设计、多阶段拆解或跨仓协作 | 默认确认需求设计（含测试期望）、进入环境验证和合并主分支，关闭复盘，评审上限 2 轮 |
| **实证** | 关键架构、高不确定性或需对抗实测验证 | 从严门禁、强化实跑证据与独立审查 |

## 常用入口与命令

运行时采用纯 Python 标准库并通过 `uv` 打包安装为全局 `loop` 命令（不依赖系统 `python3`，无需提前编写个人配置）：

| 你想做什么 | 运行命令或入口 |
| --- | --- |
| 体检本机环境与平台 CLI | `loop doctor --format text` |
| 首次初始化或引导接入新仓库 | `loop init`（先预览可用 `loop init --dry-run`，按 `needs_answers` 补齐答案并确认后写配置） |
| 核对桌面工具、字段和权限 | `loop desktop capabilities --schema desktop.v1 --json` 只读列出示例和实际后果，不执行示例。缺少协议时仍可用 `loop status --json` |
| 核对工程与历史 | `loop desktop repos --schema desktop.v1 --json` 按主仓汇总，按需加 `--include-ended`。仅在选定主检出后用 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json` 预览，不写入 |
| 核对运行与名额 | `loop desktop observe --schema desktop.v1 --json` 同轮查看台账未停、宿主状态、占用与排队。过期观测按未知处理，角色候选只表示当前配置 |
| 读取正文与提问 | `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json` 用登记主仓和单号查当前正文。加 `--version 1` 核对指定版本。仅 `matched` 可作设计依据，窗口草稿不算答复 |
| 查复盘依据 | `loop desktop retro-inventory --schema desktop.v1 --json` 查逐仓缺口。用同协议的 `retro-reports` 查索引，`retro-report --plan-sha256 <摘要>` 查指定版本。草稿不作已转单或已验证依据 |
| 核对偏好与提示词 | `loop desktop config-read --schema desktop.v1 --json` 在本机读取逐项来源、角色候选和三层提示原文。共享材料只写核对结论 |
| 试算偏好草稿 | `loop desktop config-preview --schema desktop.v1 --json` 从标准输入读取 JSON。按层传 `edits`，用 `set` 设值或 `remove` 恢复继承。核对全部工程和三档新路线，不落盘 |
| 保存偏好或本机登记 | 搭档或独立桌面核对影响后，用 `loop desktop config-apply --schema desktop.v1 --json` 从标准输入传原 `edits` 和 `preview_id`。冲突刷新重算，中断先回读，只恢复未完成项。本机登记用 `layer=registration` 和 `repo` 单仓单独确认，不改变单次授权 |
| 查看或校验分层配置 | `loop config show` / `loop config check` / `loop config template` / `loop config plan-defaults` |
| 不知下一步或排障求助 | `loop help`（或调用随包只读向导技能 `xxn-lite-loop-help`） |
| 查看版本、检查更新或查看发布内容 | `loop --version` / `loop-install --check` / `loop-install --changelog` |
| 同步技能目录或原地升级工具 | `loop-install --dry-run` / `loop-install` / `loop-install --upgrade --dry-run` |
| 查看需求状态与待执行动作 | `loop status --json` / `loop next --json` |
| 获取内置方法论正文与辅助技能路径 | `loop help --method <名称> --bundle` / `loop help --method <名称>` / `loop help --skills` / `loop help --skill <名称>` |
| 获取本机守门 Hook 脚本路径与协议说明 | `loop guard --print-hook-paths` / `loop guard --help` |
| 交付/修复会话受控开 PR 或幂等复用 | `loop pr create --brief <简报key> --title <标题>` |
| 模板查看与设计/简报校验 | `loop template <design\|brief\|receipt\|ruling\|bell\|plan\|confirm\|retro\|follow>` / `loop design-check --file <路径>` |
| 需求复盘指标、笔记清理、校验与出仓脱敏 | `loop retro metrics --all-ended --json` / `loop retro notes` / `loop retro notes --apply` / `loop retro validate --file <路径>` / `loop retro redact --file <路径>` |

### 按仓设置账号、范围和轨道

- 用 `loop config template --scope json` 查看 `.loop-config.json`。顶层 `repos` 列出仓库，`groups` 把组名映射到非空仓库列表。`repos_config.<repo>.local_path` 指向本地主检出。按仓 `forge`、`host`、`owner` 指定平台、站点和登录账号。同平台同主机可沿用顶层 `owner`，跨平台或跨主机必填 `repos_config.<repo>.owner`，缺失时阻断写入。
- `status`、`next`、`patrol`、`retro metrics` 选用 `--group <组>` 或 `--repo <仓>`，两者互斥。单需求动作去掉 `--group`，`follow` 的 `--group` 指跟进群名或别名。仓可重复、逗号分隔或用 `.` 指已登记主检出或已认领工作目录对应的当前仓。按 `--issue` 过滤不得退场，过滤结果不能用于全仓退场或影响其他组；专职分组/分仓调度与巡检按同范围确认空闲后自行退场，不动全局或其他组定时器。
- 外发前按目标仓检查敏感词。`.loop-config.json` 的 `repos_config.<repo>.outbound_redact` 优先于顶层 `outbound_redact`。默认 `public` 合并个人 `<loop_home>/redact.yaml`、目标仓和已知本地参与仓 `.xxn-loop/redact.yaml` 的顶层与 `public_only` 规则。`internal` 只查个人和目标仓顶层，`repo_only` 只查目标仓顶层。复盘出仓仍查两层。
- 词典可选，存在时须有 `v: 1`。日常输入命中时 Stage A 返回 `rc=1`，远端零写入。按字段、行号和规则序号脱敏后重试，不转述原词。用 `loop config check --json` 核对生效策略和词典错误，用 `loop doctor --json` 查配置漂移。
- 全局查询遇到部分仓不可达时，先看 `incomplete_repos`。内网仓可在 `.loop-config.json` 设 `repos_config.<repo>.allow_offline` 为布尔值 `true`（默认 `false`）。该仓在线时照常计数，离线时列入 `offline_skipped_repos`，其他仓可继续开会话。显式查询离线目标仍报错。
- 群跟进开始按单次 mode、个人 `follow.mode`、默认 native 选执行者，工程不可覆盖。`follow_mode=external` 只投外部宿主，受管根轻量认领，拉取和写操作传完整认领号。投递未知查原任务，切换前先停、验退并释放。见 `loop help --method follow`。
- 个人 `preferences.yaml` 的 `concurrency` 下，`max_mainline_sessions` 限全机主线，`max_group_mainline_sessions` 限各组或未分组单仓，共享仓同时受所属各组约束。`max_follow_sessions` 单限全机跟进。值为正整数或 `null`（不限），组限不得高于已设的全机主线限额。满额排队，启用限额且有 `incomplete_repos` 时暂停开会话。
- 按仓声明 `tracks` 和 `default_track`。每轨 `base` 必填，`test` 可选，`release` 默认沿用起点规则。允许精确名或非空规则列表，`*` 和 `?` 不跨斜杠，禁 `**`、`[]` 和首段可匹配 `loop` 或 `loopwork` 的规则。`default_base`、`default_test`、`default_release` 须为命中规则的确定分支名。
- 路线 `repo_tracks` 按仓绑定 `track`、`base_branch`、`test_branch`、`release_branch`。单轨自动选取，多轨无默认时显式选。单个精确起点可推断。未指定测试目标且无默认则跳过联调，发布目标依次取默认发布分支、起点。未配轨道的仓省略绑定，从平台默认分支起步并发布。

## 主链路高频写命令与必填字段速查

仅凭以下公开入口与各子命令 `--help`（如 `loop record --help`、`loop receipt --help`、`loop merge --help`、`loop close --help`）即可走通完整需求闭环：

1. **建单（搭档）**：`loop new --repo <owner/repo> --title <标题> --file <设计或说明.md>`（6 节设计模板见 `loop template design`）。
2. **记推进路线（搭档）**：`loop record plan --issue <仓#号> --file <plan.md> --json`（`--file` 同时支持 YAML frontmatter 与纯 JSON；必填 `version`、`stages` 每项含 `id`/`name`/`task`/`done_when`，有 `tier` 且零个人偏好时自动套用档位预设，无 `tier` 时必填 `gates`；离线校验 `loop template plan --validate --file <plan.md>`）。
   - 用户在“待您裁决”选改计划或回需求规划后，按等待提示加 `--refs <ask:待您裁决:…>`，用本地提问键。新路线须立即生效。回需求规划时 `redo` 至少含 "2" 和 "4"，`stages` 先排 "2" 再排 "4"。
3. **更新需求设计（搭档）**：`loop design --issue <仓#号> --file <design.md>`（离线校验 `loop design-check --file <design.md>`；阶段 1 在回执正文交回可行性、范围与风险，阶段 2 单元会话通过 `loop receipt --brief <简报key> --file <回执.md> --design-file <design.md>` 随回执提交）。
4. **需求开工与暂停（搭档）**：`loop record run --issue <仓#号> --file <run.json> --json`（可选追加 `--body <说明>` 覆盖正文，但必填字段 `state` 须通过 `--file` 传入，仅支持 `on` / `off`）：
   - 开工纯 JSON：`{"state": "on", "body": "确认路线，开始推进"}`（或 YAML frontmatter `---` 块内写 `state: on`）；
   - 暂停纯 JSON：`{"state": "off", "body": "暂停推进"}`（或 YAML frontmatter `---` 块内写 `state: off`）。
   - 暂停时，巡检对退出或缺失的在途会话只报 `paused_suspended`，已有停机原因仍生效。恢复开工若返回 `resumable_briefs`，按其中的全限定简报键优先唤醒原会话。
5. **调度查动作、写简报与停会话（调度）**：`loop next --json` → `loop brief --action <动作key> --json`（交付/修复自动准备 `loop/*` 基线分支）；提问/自动确认/门铃/停跟用 `loop record <ask|confirm|bell|follow> --action <动作key> --json`；停会用 `loop stop --action <动作key> --json`。
6. **单元认领（单元会话）**：交付/修复在基于远端 `loop/*` 基线创建的独立 Git linked worktree 内执行 `loop claim --brief <简报key> --json`（多仓附加仓加 `--join <根claim_id>`）；非代码单元轻量认领执行 `loop claim --brief <简报key> --mode light --json`；已停简报释放用 `loop claim --release --brief <简报key> --json`。
7. **交付推送、受控开 PR、非作者独立实证与交回执（单元会话）**：
   - 阶段 2 按测试期望列明环境、构建责任人、操作授权、费用上限与证据缺口。调度派发阶段 4 前按当前需求基线核对所需产物和审查记录，缺项通知搭档协调，补齐授权和证据后再派。
   - 阶段 4 首次全量，修复后默认增量复验原问题、受影响项和缺少有效通过证据的项。逐项注明实跑结果或复用依据。涉及核心链路、影响不清或明确要求全量时，重跑全部测试期望。新合入后，即使没重开阶段 4 也要重新核对。简报列出 `impact` 时，交付者或修复者在 `checks` 声明影响范围。验收者独立核对，按简报逐项提交 TE 证据，漏项、复用来源不符或扩验缺理由都会被拒收。即使无业务影响也须逐笔实跑 `CHANGE-1` 等改动检查。

在工作台的**需求详情 → 进展**中，点阶段 4 的**查看依据**追溯实测记录。展开**重新规划**，粘贴候选计划，点**预估复验**核对待合入单元和必验范围。

用 `loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json` 查看复验依据。加 `--plan-stdin` 从标准输入试算候选计划，不落账。阶段 4 设置 `full_retest: true` 可要求全量，已完成时须同时重开 4。

删除阶段 4 后若预览提示缺口，请恢复阶段 4，或在其余交付合入、修复和问题处理完毕后重新签发独立交付简报，逐项实测并合入。旧简报不能覆盖签发后的合入、验收重开或有效回执。
   - 高成本评测保留 `problems[].repro` 全步骤。若另给 `smoke_repro`，修复只跑离线单测和最小冒烟。阶段 4 首验或需重跑该基准时统一跑全套。同一 HEAD 遇基础设施或网络瞬断可保留已过分片，仅补失败分片。
   - 先推送干活分支 `git push origin HEAD:refs/heads/loopwork/...`，再执行 `loop pr create --brief <简报key> --title <标题> --json`（可加 `--body <正文>` 或 `--body-file <工作目录内文件>`，二选一。文件用 UTF-8，`-` 读标准输入。正文非空、无 NUL，含 `Loop: <主仓>#<号>` 归属行最多 256 KiB。严禁直调平台建 PR 命令）；完成本地快检与非作者独立实证验收后即可交回，勿在交付/修复会话内同步等待远端 PR CI（远端 required CI 门禁由调度合进基线时校验）；
   - 无独立审稿写子命令：交付（`3.x`）与修复（`3.修-B<k>`）须把逐轮非作者独立实证验收（及高危按需深审）结论写入回执 frontmatter 的 `reviews` 列表（每轮必填 `round` 从 1 递增、`pass` 布尔、`blocking` 非负整数、`summary`）。有阻塞时附等长 `blocking_items`，逐项写 `anchor`、`trigger_surface`、`scope_origin`。随 `loop receipt --brief <简报key> --file <回执.md> --json` 一次原子落盘（worktree 单元认领后自动绑定，亦可显式传 `--claim '<认领ID>'`；非代码轻量认领单元须显式传 `--claim '<认领ID>'`）；
   - 回执其余核心字段：`status`（`完成`/`卡住`/`待确认`）、`checks`（交完成必填且全部 `ok: true` 覆盖简报 `done_when`）、修复批次必填 `fixes`、阶段 4 必填 `result`（有问题时附 `problems`）；**交付/修复回执记录的 `delivery_pr`（`{pr, head}`）由回执提交命令自动读取平台 PR 填充，严禁在回执文件中手写 `delivery_pr` 或 `by`**（交回前离线校验 `loop template receipt --validate --brief <简报key> --file <回执.md>`）；裁决单元用 `loop ruling --brief <简报key> --claim '<认领ID>' --file <裁决.md> --json`（必填 `outcome`、`instructions`）。
8. **确认答复与合并（搭档 / 调度）**：
   - 确认答复：`loop record confirm --issue <仓#号> --key <confirm键> --refs <ask本地键> --file <confirm.md> --json`（模板 `loop template confirm`；受控代合主干须写 `decision: 同意`、`delegate_merge: true` 及与提问完全一致的 `targets`）；
   - 阶段 PR 合进 `loop/*` 基线（仅调度）：`loop merge --action <动作key> --merge-method <merge|squash|rebase> --json`；
   - 联调前核实交付和修复均已合进需求基线。搭档或调度用 `loop merge --to-test --issue <仓#号> --json` 单向合到各仓测试分支，可加 `--repo <参与仓>`。禁止反向合入 `loop/*` 或 `loopwork/*`。预合冲突全批停步，部分成功按 `completed_repos` 和恢复命令处理。
   - 合主干先展示目标分支、候选版本、改动范围、检查结果、合并方式。默认人工合入。代合须仓库 `allow_mainline_merge: true`、本次明确授权、`targets` 快照一致且门禁通过。
   - 受控合进发布分支（搭档/调度，与 `--action` 互斥）：`loop merge --mainline --issue <仓#号> --repo <owner/repo> --pr <PR号> --merge-method <merge|squash|rebase> --json`（`--repo`/`--pr`/`--merge-method` 按需选传）。
     `--pr` 接受正整数、GitHub `#42` 或 GitLab `!42`、带仓名的引用或同仓同站点完整 PR/MR URL，不带凭据、查询串或锚点。仓库锁定的合并方式不可覆盖，GitLab 不支持 rebase。
   - GitHub 仅落后无冲突时用 `loop merge --mainline --update-branch --issue <仓#号> --repo <目标仓>` 正向同步。返回 3 时核实新 head 和 CI，通知搭档用 `loop reask --ask <全限定提问键>` 重确认。GitLab 落后转入修复，禁改写历史。
   - 主干纯冲突直修。阶段 4/5 按实填 `mainline_conflict: true`、`conflict_repo` 和 `conflict_files`，阶段 5 只读且 `status`、`reason` 均填「卡住」。停会后按「主干合并冲突」提问，由搭档引用该提问，`decision: 拒绝`、`choice: 转入3.修解冲突`。有争议或触限仍走裁决。独立修复分支正向合入发布分支、保留双亲合回基线，复测再确认。
9. **一键关单 / 串联收尾（搭档 / 调度）**：`loop close --issue <仓#号> --result <完成|暂停|放弃> --reason <原因> --all-steps --json`（单锁串联执行表 A4 全步骤，中断后可原样幂等重跑；调度按动作逐步执行用 `loop close --action <动作key> --json`）。

## 宿主中立外部协议示例

- 外部定时器可运行 `loop patrol --dry-run --prescreen --json`。无 Webhook 时，巡检会话每轮先运行同一命令。返回 `10` 静默待命，`0` 唤醒执行正式 `loop patrol`，`1` 降级执行常规巡检。未配置宿主快照时按台账和提醒预筛，已配置的快照不可信时返回 `1`。仅预筛更新 `<loop_home>/state/patrol-prescreen-state.json`，重复唤醒至少隔一个巡检周期，有发现等至少 15 分钟，仅静态提醒或被动态至少 60 分钟，`--force` 强制唤醒。可在巡检目录、已登记主检出或 Loop 根目录外非工作树目录执行。
- 非迟到交回需唤醒调度时，优先用 `XXN_LOOP_HOST_WAKEUP_CMD`，其次用 `.loop-config.json` 的 `host_wakeup_cmd`。从标准输入接收 JSON 事件，失败只告警，不重交回执。可信快照确认范围内调度缺席时，巡检等 `grace_seconds` 后首次补敲，否则及重复补敲按 `bell_reminder_minutes`。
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
  - 客户端不直接读配置时，启用 Hook 桥接插件并指定配置路径。核对 `matcher` 大小写，完整透传 `tool_input`。按退出码判断的 `PreToolUse` 优先用 `--protocol exit-code`，误用 `decision-json` 会把拒绝当作成功。通过客户端在已认领工作树内预演 `git push --dry-run --force . HEAD:refs/heads/loopwork/guard-check`，确认守门在执行前拒绝强推。
  - 顶层 `cwd` 表示会话目录。`tool_input` 或 `toolCall.args` 的命令目录接受 `Cwd`、`cwd`、`workdir`、`working_directory`。除小写 `cwd` 外也可写在顶层。相对路径按会话目录解析，别名冲突时拦截。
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
- 开工先运行 `loop help --method <名称> --bundle` 加载随包 `common.md` 和 `<名称>.md`。单查用 `loop help --method <名称>`。随后按团队 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md`、个人全局 `<loop_home>/hints.md` 的顺序加载已有提示。提示词仅作提醒，冲突时让位。共享简报不内联正文。把本机分仓文件加入主检出的 `.git/info/exclude`，避免提交。
- 独立工作树逐文件优先读取本地 `.xxn-loop/`，缺少的提示词、`preferences.yaml` 和模板自动回退到主检出，Git 忽略的文件也生效。日常外发和复盘脱敏都对两边的 `redact.yaml` 取并集，任一侧异常都阻止外发。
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
