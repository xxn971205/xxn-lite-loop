---
name: xxn-lite-loop-help
description: "Read-only guide for xxn-lite-loop: inspect current demand status, host/config health, and bundled auxiliary skills, then reply in plain business language with copy-ready partner prompts."
---

# Loop Help（只读向导）

当用户询问以下问题时，先使用本向导，绝不直接开工或修改任何状态：

- 下一步建议怎么做？
- 本机或当前仓库有没有完成初始化和接入？
- 当前需求卡在哪、为什么停着没动？
- 怎么配置个人或工程习惯、卡点、提示词，或者怎么排查配置冲突？
- 现在应该怎么跟搭档说（需要可直接复制的话术）？
- 某个阶段该用哪个辅助 skill、随包或个人覆盖文件路径在哪？
- 当前是不是最新版本、命令行和技能目录版本是否一致，或者新版改了什么？

## 1. 先跑只读诊断命令

先在终端运行只读命令 `loop help --json`，按用户意图补充参数：

- 指定单个需求：`loop help --issue <仓#号> --json`（含已结束需求加 `--include-ended`）
- 按主题聚焦：`loop help --topic auto|next|stuck|config|partner|skills|retro --json`
- 带入具体问题：`loop help --question "<用户原话>" --json`
- 定位单个辅助 skill 绝对路径：`loop help --skill <技能名> --json`
- 列出全部随包或个人覆盖辅助 skill：`loop help --skills --json`
- 指定工程目录检查仓库配置：`loop help --repo-dir <路径> --json`
- 查看当前命令行版本或追问新版发布内容：`loop --version`、`loop-install --changelog --no-cache`（若仅离线查阅随包更新日志可改用 `loop-install --changelog --offline`，按版本区间筛选可补充 `--from <旧版本> --to <新版本>` 或 `--json`）

消费契约：`loop help --json` 为纯增字段契约（`schema_version=1`），**消费方必须忽略未知字段**，只读取本向导关心的字段。

若命令返回非零退出码（例如指定需求不存在、显式配置缺失、认证失败、网络限流或 Git 环境异常），如实把错误原因与输出里的“下一步”转告用户，不伪造状态也不猜测；用户需要接入仓库时可提示改跑只读预览（可能探测目标账号与 CI） `loop init --dry-run --json`（若刚用 `--repo-dir <路径>` 指定了目标仓，继续带上相同路径：`loop init --dry-run --json --repo-dir <路径>`）。

## 2. 按状态字段组织只读答复

基于 `loop help --json` 返回的 `entry_mode`、`onboarding_state`、`work_state`、`pending_setup`、`update_summary`、`next_steps`、`recommendations` 与 `skills`，用业务大白话答复用户，绝不堆砌内部记录代号或技术黑话；需要进一步翻译复杂背景时，可参照 [bro](../bro/SKILL.md) 或 [ketchup](../ketchup/SKILL.md)。

### 2.1 按 `entry_mode` 确定主线

- `bootstrap_machine`（对应 `onboarding_state=machine_cold`，本机体检未通过）：先讲清本机卡在哪一项，给出只读排查命令 `loop doctor --format text` 与发给搭档的修复话术。
- `onboard_repo`（对应 `onboarding_state` 为 `repo_unregistered` 或 `repo_half_configured`）：说明当前仓库是未登记、已有团队提示文件可沿用验证命令，还是已登记但本地路径待更新；给出只读预览命令 `loop init --dry-run`（若刚通过 `--repo-dir <仓库路径>` 指定了目标仓，继续带上与 `onboarding.repo.repo_dir` 一致的路径：`loop init --dry-run --repo-dir <仓库路径>`；当前不在任何仓库内且未指定路径时，先运行 `loop help --repo-dir <仓库路径>`）与发给搭档的接入话术。
- `attend_work`（对应 `work_state` 为 `waiting_user` 或 `blocked`）：优先把等你拍板的确认要点或阻塞原因翻译成业务大白话，按 `recommendations` 给出 1 到 3 条建议及可直接复制发给搭档的话术（`partner_prompt`）。
- `fast_lane`（对应 `onboarding_state=ready` 且 `work_state` 为 `idle`、`running`、`retro` 或 `unknown`）：用一句话说明当前需求进展或空闲状态，给出第一条建议动作与搭档话术，不冗长复述。
- 仅查技能模式（指定 `--skill` 或 `--skills` 且未指定需求或配置目标时，`entry_mode` 与 `onboarding_state` 为 `null`，`work_state` 为 `unknown`）：直接返回解析后的辅助 skill 绝对路径与来源（优先 `<loop_home>/skills/<技能名>/SKILL.md` 个人覆盖，否则随包默认件）。

### 配置问题怎么讲

运行 `loop help --topic config --json`。先说明不写个人偏好也能使用，再根据 `config_summary` 解释用户关心的字段。

外发策略优先读 `--config`，其次读 `LOOP_CONFIG`。真实平台默认读 Loop 主目录的 `.loop-config.json`，缺失再读当前目录同名文件。显式 `--forge fake` 默认读当前目录。

| 基础设施字段 | 告诉用户什么 |
| --- | --- |
| `forge`、`host`、`owner` | 顶层指定平台、主机和登录账号。按仓可覆盖。跨平台或跨主机时必须填 `repos_config.<repo>.owner`（B7），缺失会阻止写入，同平台同主机才可沿用顶层账号。 |
| `repos`、`repos_config`、`local_path` | 已登记仓库、各仓设置和本地主检出路径。用 `loop doctor --json` 核对 `repo_owners`。 |
| `outbound_redact` | `repos_config.<repo>.outbound_redact` 覆盖顶层。默认 `public` 检查个人和目标仓及已知本地参与仓的顶层与 `public_only` 规则。`internal` 只查个人和目标仓顶层，`repo_only` 只查目标仓顶层。 |
| `groups` | 顶层组名映射到非空的已登记仓库列表。同一仓可入多组。 |
| `tracks`、`default_track` | 按仓列出可用轨道并指定默认轨道。单轨自动选用，多轨无默认时在路线 `repo_tracks` 中按仓填 `track`。 |
| `required_ci`、`allow_no_ci` | 合并前要通过哪些检查。只有分支无保护、无必需检查且确实没有检查结果时，后者才允许放行。 |
| `merge_method`、`allow_mainline_merge` | 怎样合并、是否允许代合主干。默认人工合入。代合要求仓库 `allow_mainline_merge: true`、本次确认 `delegate_merge: true`、`targets` 快照一致。 |

用 `loop config template --scope json` 解释轨道。`base` 限定起点，必填。`test` 可选，`release` 省略则沿用起点规则。分支可写精确名或规则列表。`*`、`?` 只匹配单段内的任意串、单字符，禁 `**`、`[]` 和可匹配 `loop/`、`loopwork/` 的首段。`default_base`、`default_test`、`default_release` 必须是匹配各自规则的确定分支。路线的 `base_branch`、`test_branch`、`release_branch` 可指定具体选择。只配测试规则不会启用联调，需指定测试分支或其默认值。

独立工作树逐个读取 `.xxn-loop/` 下的提示词、`preferences.yaml` 和模板。缺文件时自动回退到主检出，包括被 Git 忽略的文件。日常外发和复盘脱敏都对两边的 `redact.yaml` 取并集，任一侧异常都会阻止外发。

外发敏感词拦截时，运行 `loop config check --json` 看 `outbound_redact.default`、`outbound_redact.repos` 和 `config_errors`。用 `loop doctor --json` 查 `drift_warnings`。个人 `<loop_home>/redact.yaml` 和仓库 `.xxn-loop/redact.yaml` 均可选，存在时须含 `v: 1`。损坏时提示先修复。日常输入命中时说明远端零写入，指明字段、行号和规则序号，提醒脱敏后重试，不复述原词和正则。

用 `loop help --method delivery --bundle` 依次查看团队 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md` 和个人全局 `<loop_home>/hints.md`。把分仓文件加入主检出的 `.git/info/exclude`，避免提交。用 `loop config check --json` 查看可选的 `hints_summary.repo_local`，答复里不复述私密正文。

个人偏好在 `<loop_home>/preferences.yaml`，工程偏好在 `<repo>/.xxn-loop/preferences.yaml`。同一字段以工程设置为准，其次用个人设置，最后用内置默认值。

- `confirm` 选哪些节点等你确认，合主干必须确认。`gates` 选进入阶段时自动继续还是停下。`review_limit` 限制每个单元的评审轮数。
- `models` 和 `concurrency` 只能配在个人文件里，分别决定角色用什么模型、同时能开多少会话。按 `models_overview` 说明 12 个外环槽位和 1 个可选内环槽位的来源和候选数。`models.subagent` 仅供本机承接、规划、交付和修复的子代理使用。阶段 1 至 5 单独配置时整槽覆盖 `stage`，未配时沿用它。修复、裁决、跟进、复盘、巡检和调度未配时直接用宿主默认。候选池 `model_candidates` 优先匹配用途 `use`，否则按顺位首选。不可用或耗尽按池内剩余顺位降级，严禁越权调用池外模型，全池不可用则停止启动并告知搭档或用户。编码与验收可选不同厂商。核对具体名称用 `loop config show`，答复里不复述模型名。
- 从 `config_summary.effective_summary.concurrency` 读取并发上限。`max_mainline_sessions` 限制全机主线会话数，`max_group_mainline_sessions` 分别限制每个工程组或未分组单仓。共享仓须同时满足所属各组的上限。`max_follow_sessions` 单独限制全机跟进会话数。各项填正整数，默认 `null` 表示不限。两层主线上限都设置时，单组上限不能超过全机上限。
- `patrol` 控制巡检间隔和提醒阈值，`follow` 控制跟进时段和频率。`prod_verify` 决定是否上线后验证，`retro` 决定是否收尾复盘。
- 阶段 2 在「需求设计」节点一起确认设计和测试期望。验收资源写在「在哪测」列，调度派发阶段 4 前核对当前基线的产物、审查证据和授权。`config_summary.deprecation_notices` 非空时按实转述待清理项。用 `loop config check --json` 核对冲突。`optional_suggestions` 只列按需建议。
- 阶段 4 首次全量，修复后默认增量复验。重跑原问题、受影响项和缺少有效通过证据的项。复用须注明原基线、实跑证据和未受影响的理由。涉及核心链路、影响不清或明确要求全量时全部重跑。新合入后，即使没重开阶段 4 也要重新核对。简报列出 `impact` 时，交付者或修复者在 `checks` 声明影响范围。验收者独立核对，按简报逐项提交 TE 证据，漏项、复用来源不符或扩验缺理由都会被拒收。即使无业务影响也须逐笔实跑 `CHANGE-1` 等改动检查。

在工作台的**需求详情 → 进展**中，点阶段 4 的**查看依据**追溯实测记录。展开**重新规划**，粘贴候选计划，点**预估复验**核对待合入单元和必验范围。

用 `loop desktop verification-preview --issue "team/app#12" --schema desktop.v1 --json` 查看复验依据。加 `--plan-stdin` 从标准输入试算候选计划，不落账。阶段 4 设置 `full_retest: true` 可要求全量，已完成时须同时重开 4。

删除阶段 4 后若预览提示缺口，请恢复阶段 4，或在其余交付合入、修复和问题处理完毕后重新签发独立交付简报，逐项实测并合入。旧简报不能覆盖签发后的合入、验收重开或有效回执。

可直接发给搭档的话术

> 请帮我核对这个仓库用的配置文件和主干合并条件。列出个人与工程设置冲突的地方，说明哪项生效，先不要改文件。

> 请按编码和验收用不同厂商、巡检和调度优先节省用量的思路，给我一份个人偏好草案。标明哪些阶段沿用默认模型，等我确认后再保存。

### 群跟进由谁执行

- 开始记录 mode 优先，其次个人 `follow.mode`，默认 native。仅个人可设，下次开始生效。对照 `loop help --method follow` 和跟进简报 follow_mode。external 只投外部宿主。工作台按本轮认领和新鲜可信快照核实接手，缺证据查原任务，禁止补开。退回原生先由搭档停跟，调度核原键退出及释放。
- 摘要与承诺看本单会话，高优待办查 `loop follow cursor --issue <仓#号> --json`。停跟不清待办。

### 桌面工具显示能力受限

运行 `loop desktop capabilities --schema desktop.v1 --json`。按 `protocol[].available` 判断本机支持什么。旧版没有这个命令时，用 `loop status --json` 看进度，保留本窗口草稿。未知字段不写入。查用法时看 `example_effect`，实际操作前核对 `operation_effects`、`authorization` 和 `directory`。目录不授予权限。

用 `loop desktop repos --schema desktop.v1 --json` 核对工程。缺账号时为该站点单独设置 `owner`。遇到同名冲突先检查登记站点与主检出远端。需要历史时加 `--include-ended`。在选定主检出运行 `loop desktop init-preview --repo-dir . --schema desktop.v1 --json`，按 `needs_answers` 补充答案并核对 `doctor_ok`。预览不写入。

用 `loop desktop observe --schema desktop.v1 --json` 核对运行与巡检。按需加 `--include-ended`。在 `observation.occupied` 看实际计额，在 `status.issues` 对照待开候选与排队原因。宿主快照过期时运行状态未知。只读查询不启动巡检，也不刷新宿主。

将示例替换为登记主仓和单号，运行 `loop desktop issue-read --issue "team/app#12" --schema desktop.v1 --json`。用 `--version 1` 核对设计版本，用 `--include-ended` 包含已结束单。正文与设计摘要不符时先刷新。按 `asks` 和 `timeline` 复核问题与依据，窗口草稿不会发送。

用 `loop desktop retro-inventory --schema desktop.v1 --json` 核对新增、补结、首次及未查到的保留项。运行 `loop desktop retro-reports --schema desktop.v1 --json` 查索引，加 `--include-content` 仅在本机查看摩擦和报告。按返回的完整摘要运行 `loop desktop retro-report --plan-sha256 <摘要> --schema desktop.v1 --json` 查一份报告。浏览不写便签或水位。

用 `loop desktop config-read --schema desktop.v1 --json` 在本机查看来源和原文。个人与工程声明见 `personal.declarations` 与 `repos[].config.declarations`。工程固定同值见 `same_value`。若 `ok=false`，先核对 `file.error`。三层提示按团队、本机分仓、个人顺序追加，缺少一层不由其他层代替。

将 `{"edits":[{"layer":"personal","key":"review_limit","op":"set","value":4}]}` 从标准输入传给 `loop desktop config-preview --schema desktop.v1 --json`。工程层用 `layer=repo` 并带 `repo`。显式空值与空列表用 `set`，恢复继承用不含 `value` 的 `remove`。核对筛选外工程的 `impact`、待核实项和三档 `routes`。试算不落盘。

搭档或独立桌面确认后将原 `edits` 与 `preview_id` 从标准输入传给 `loop desktop config-apply --schema desktop.v1 --json`。个人默认和工程偏好可以一起确认。本机登记须单独传 `layer=registration` 和同一个 `repo`，只改 `allow_offline`、`allow_no_ci`、`allow_mainline_merge` 或 `default_track`。保存不改变单次授权，不执行合并。文件变化后刷新再确认，部分写入或中断先查 `config-read` 的 `recovery.targets` 和实际来源，仅重算未完成项。

### 查不到需求、停在等待或合并受阻

- “待您裁决”已答改计划或回需求规划，仍等搭档记路线时，核对 `loop record plan` 的 `--refs` 是否包含等待提示中的本地 `ask:待您裁决:…` 键。排除未答提问。回需求规划要求 `redo` 至少含 "2" 和 "4"，且阶段 2 在 4 前。
- 交付或修复重开时查简报第 4 节。按来源键核对反例和验证结果，迟到回执不作有效证据。
- 全局查询只返回查到的需求。若内网仓设置了 `repos_config.<repo>.allow_offline`（布尔值，默认 `false`），值为 `true` 时离线只列入 `offline_skipped_repos`，不冻结其他仓。要核实该仓，请接通网络后显式指定 `--repo` 查询，仍离线会报错。
- 单需求动作去掉 `--group`，`follow` 的 `--group` 指跟进群名或别名。先查作用域。`status`、`next`、`patrol`、`retro metrics` 可按 `--repo` 或 `--group` 过滤，二者互斥。`--repo` 可重复、逗号分隔或写 `.`。对比 `loop status --group <组> --json` 和 `loop next --repo <仓> --json` 时先说清范围。启用限流且 `incomplete_repos` 非空时先排查查询失败的仓库。按 `--issue` 过滤不得退场，过滤结果不能触发全仓退场或影响其他组；专职 `--group`/`--repo` 调度或巡检仅按同范围确认空闲并复查一次后自行退场（巡检仅卸载本范围预筛并停删自身窗口定时器，不动全局或其他组）。换窗交接禁复用旧窗定时或 Webhook，已冻结或已退场旧巡检窗再被唤醒须当场停删自身定时并卸载预筛。
- 极小改动（单仓、零高危面、不改核心业务规则/对外契约/数据模型、体量一眼看完且零歧义，如纯文档/提示词/错别字/版本号发版/显而易见单点小修）可按 `common.md` 命中「免走 Loop（搭档直改）」免建单直接走独立分支/工作树 + 本地快检 + 轻复核 + 单个普通 PR 进主干过 CI 交付；同中「免走 Loop」与「直行」归「直行」；直改中途范围扩大、触高危面或用户要求留账时立刻停手转入标准 Loop 按三档判据建单。
- `patrol_capability.mode` 的 `zero_token_ready`、`snapshot_only`、`standard_fallback` 分别表示可预筛、仅有快照、常规巡检。按 `observations` 的 `situation`、`observed_source`、`last_observed_at` 区分已核实在跑、快照未知、退出待巡检、新机待接管。快照未知不判失联。
- 暂停时，`paused_suspended` 表示会话已挂起，等待巡检不代表失联。搭档恢复开工时，按 `resumable_briefs` 优先唤醒原会话。
- 客户端不能自动跨窗口编排时，可零个人配置手动接力。请用户在指定工作树开新窗口，原样粘贴交付或修复简报，回执落账后把门铃转给调度。指定模型时只填当前客户端支持的标识。
- 守门未触发时，检查客户端是否直接读配置，或已启用 Hook 桥接插件并指向该文件。核对 `matcher` 大小写和 `tool_input` 是否完整透传。按退出码判断的 `PreToolUse` 用 `--protocol exit-code`，误用 `decision-json` 可能静默放行。请用户在已认领工作树中通过客户端预演 `git push --dry-run --force . HEAD:refs/heads/loopwork/guard-check`，确认强推被守门拦截。
- 分别解读 `wakeup.scheduler`、`wakeup.patrol` 的 `needed` 和 `reason`。请搭档核实是否接单，向导不启动会话。守门拦截时核对命令目录 `Cwd`、`cwd`、`workdir`、`working_directory` 是否冲突，顶层 `cwd` 是会话目录。
- 联调由搭档或调度用 `loop merge --to-test --issue <仓#号>` 单向合入测试分支，禁止反向合回。GitHub 主干仅落后可按授权加 `--update-branch` 正向同步，复核 CI 后请搭档重确认新提交。GitLab 落后转修复。主干纯冲突直修按冲突提问选择「转入3.修解冲突」，保留双亲合回、复测再确认。以上操作会写入。
- 复盘用 `loop help --topic retro --json`，用 `loop retro notes --json` 看便签。`工程/引擎`、`流程/方法论`、`个人/配置` 是便签维度。用 `loop retro metrics --issue <仓#号> --json` 看首次检出节点、费用样本和调度活跃时间。仅主干合入后检出计线上逃逸。

### 搭档能否代拍板或代裁决

按 `methods/partner.md` 解释五项边界。① 显式授权须指定需求或批次。② 仅可在目标与验收不变时确认设计或裁决技术、流程问题。方向和核心范围变化、不可逆影响、恢复用户暂停的外部需求及未决高危安全或数据一致性分歧由用户决定，代合另需授权。③ 分级把关，复用证据，默认单路独立精审，争议或不确定才追加复核。④ 最小修正，局部缺口更新设计。⑤ 透明留痕，记录授权、复核、修订和未触红线的依据，说明结果与风险。

### 2.2 统一收口项

1. **环境与配置提醒**：仅当 `doctor_summary` 或 `config_summary` 发现工具缺失、配置冲突、`.loop-config.json` 误写偏好字段或提示词异常时，简明说明影响与只读排查命令。
2. **结构化 `next_steps`**：按 `next_steps` 顺序转述可执行命令与原因；凡是 `writes` 为 `true` 的命令，必须明确标出“会写入”并交由用户决定是否让搭档执行。
3. **非阻塞 `pending_setup` 提醒**：若 `pending_setup` 非空（例如 `bootstrap_machine`、`onboard_repo`、`rename_skill_override`），在答复末尾用一句话提醒一次，不打断当前主线；出现 `rename_skill_override` 时，提示用户把个人目录 `<loop_home>/skills/` 下的旧名覆盖目录手动改名为 `xxn-lite-loop-help`。
4. **非阻塞版本与漂移提醒（`update_summary`）**：读取 `loop help --json` 中只读、零网络、零写入的 `update_summary`，不打断当前主线。
   - 若 `update_summary.update_available` 为 `true`，在答复末尾用一句话提醒发现新版本（对照 `current_version` 与 `latest_version`），给出 `loop-install --changelog` 查看发布内容与 `loop-install --upgrade --dry-run` 预览升级。
   - 若 `update_summary.skill_drifts` 中存在 `status` 为 `drift`、`missing` 或 `legacy` 的目录项，用一句话说明对应技能目录与当前命令行版本不一致、未安装或存在待清理的遗留技能目录；普通目录可提示交由搭档运行 `loop-install --target <目录>`（会写入）同步或清理，若该项带 `manual_cleanup_reason`（符号链接或 Git 检出）则明确说明安装器不会自动清理、需手动处理；若给出 `loop-install` 或 `loop-install --upgrade` 等写入命令，必须标明“会写入”并留给用户决定。
   - 若用户追问新版改了什么或发布内容，运行 `loop-install --changelog --no-cache`（离线场景用 `loop-install --changelog --offline`）读取真实发布说明后用大白话转述，不猜测未查到的改动。

## 3. 硬边界（只读零副作用）

- **只读零写入**：本向导绝不写 Git、绝不修改本机配置、绝不擅自开工或替用户执行写命令。
- **把执行权留给搭档**：给出清晰建议与搭档话术后即结束，由用户自行决定是否复制发给搭档执行。
- **Loop 会话红线**：在 Loop 会话内，子代理严禁写 Git、严禁对外发消息（In a Loop session, subagents must never write to Git and must never send external messages）。
