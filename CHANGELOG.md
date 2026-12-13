# 更新日志 (Changelog)

本文件按 [Keep a Changelog](https://keepachangelog.com/) 规范记录 `xxn-lite-loop` 各正式版本的主要变化，版本号遵循语义化版本（SemVer）。

## [4.0.0] - 2026-12-13

### 新增
- 工作区解耦与按标记守门（`loop claim`）：新增 `loop claim` 命令与第 20 类台账记录 `claim`，由交付或修复会话在已切换的工作树内写入 Git 私有认领标记（`claim_marker.py`）并登记台账归属；新建简报不再写入 `workdir`，改为按认领标记与注册主检出目录（`registered_main_checkout`）+ 静态命令-角色权限表校验写权限；守门脚本（`loop-guard.sh`、`loop-guard.ps1`）新增无 Python 快速路径（含 POSIX `workspacePaths` 扫描与有界标准输入读取）并统一全部守门入口的 fail-closed 行为；双向对账 Check #5 适配工作树认领、宿主状态门控的停机认领释放及结束态核验。
- 三层自举闭环与模型槽位透传：落地「搭档 → 调度（`scheduler`）/ 巡检（`patrol`）→ 无活自动退场移交搭档」三层闭环与唤醒（`wakeup`）协议，巡检与调度支持复用在途会话或在已退场时按偏好模型重拉新一轮；CLI 与简报渲染真实消费并结构化透传 `models.scheduler` 与 `models.patrol`（共 7 个角色槽位）；随包方法论扩充至 13 份（纳入 `partner.md`、`scheduler.md`、`patrol.md` 等）并补齐异步轮询规程。
- 主干落盘实证硬闸与受控主干合入（`loop merge --mainline`）：需求收尾与关单强制核实需求基线变更已真实落盘目标主干分支（校验合并提交 SHA 与主干祖先关系，阻断仅凭台账自报放行）；新增受控 `loop merge --mainline`、`create_mainline_pr` 与 `inspect_mainline_landing`（覆盖 GitHub 与 GitLab），支持快照绑定重问、`loop/**` CI 触发、合并方式锁定（`merge_method`）与 GitLab 阶段合并请求 `squash=True`；无必需 CI 结果或远端已落盘（`already_landed`）时拒绝合并且不伪造合并见证。
- 单人体验降负与按档位直行预设：新增按档位直行预设（`plan --validate` 校验预设）、去阶段 5 化的主干合入闭环（`mainline_merge`）、一键收尾推进 `loop close --all-steps`、轻量模式（`light`）以及测试/验收线索简报附带；新增 `loop record` JSON 读写支持并拉齐各子命令 `--json` 契约。
- `loop help` 四情境首屏与公开入口自发现补齐：`loop help` 升级为四情境首屏引导，补齐 `loop template` 自发现模板以及 `loop run`、主链命令、宿主会话查询与守门脚本挂钩的帮助说明，明确 `stopped` 记录类型在 `loop record --help` 中对应 `loop stop`，并避免内嵌方法论遮蔽简报第 7 节回执命令。
- 工程体检硬闸与并行测试车道：新增按文件分桶的并行单测执行器 `gate/unit_runner.py`（`--unit-jobs`）并解耦 CI 车道；建立工程体检规范（`docs/testing-health-standard.md`）、受保护基线（`policy/health-check.json`）与「日常离线观测 + 启动前硬闸」工具 `gate/health_gate.py`，CI `changes` 作业通过受信基线 `verify-policy` 守护受保护文件。

### 变更
- 独立检查器（`gate/checker/indep_checker.py`）将 v4 认领（`claim`）、无 `workdir`、唤醒（`wakeup`）、主干落盘与管理写权限审计升级为无条件默认契约。
- 优化巡检平台查询开销，统一支持 `interval_minutes` 配置与异步巡检规程，并完成 `gate/` 热点测试复用、辅助函数去重与无用封装清理。
- 同步版本号、锁定文件、随包文档与双平台洁净舱 CI 断言至 `4.0.0`。

### 修复与安全
- 远端本地路径脱敏与零写入预检：写入平台前清洗本机绝对路径泄露风险，确保预检失败时不向远端产生任何写入。
- 修复多仓适配器 `MultiRepoForge.create_mainline_pr` 路由缺口与 `plan --validate` 档位预设校验问题（`#162`），在保持本地 50ms 上限的同时为共享 CI 放宽守门快速路径计时预算（150ms）。
- 修复巡检在已结束且含历史作废记录需求上的冷机死锁问题（`#144`），在已认领工作树拒写提示中补充 `main_checkout_hint` 指引（`#146`）。
- 加固 Windows 时钟粒度与 CI 调度抖动相关的计时断言（`#133`），并完善并行测试在 POSIX 进程组与 Windows Job Object 下的子进程回收。

### 升级与验证说明
- 升级说明：升级至 `4.0.0` 后，新建简报不再写入 `workdir`，交付与修复会话须在独立工作树内先执行 `loop claim`；升级命令行工具后请运行 `loop-install` 同步随包技能目录（可运行 `loop-install --check` 确认无漂移）。
- 双平台实机验证边界说明：
  1. GitLab 14.0.12 实机演练仓未配置 GitLab CI Runner（`shared_runners_enabled=false`、`runners=[]`），该仓实机验收覆盖了 `create_mainline_pr`、主干无 CI 拒合、`already_landed`（`platform_only` 且不伪造见证）、`inspect_mainline_landing` 及阶段 MR `squash=True`；CI 通过后的原生主干合并与 `merge-witness` 落盘由 GitHub 实机验收及全量 GitLab 14.0.12 协议回归单测覆盖。
  2. GitLab 实机验收的 22 条写命令检查器中，前 17 条沿用前序交接汇总，后 5 条及清理前后 2 次完成态检查为终棒实测，全部 0 违规。

## [3.3.1] - 2026-12-11

### 新增
- 换机「待接管」与原子批量接管 `loop sync --adopt-log`（0.3）：非已结束需求在本机 `write-log.jsonl` 缺少非 `takeover_void` 记录但平台存在本负责人非 `ledger` 记录时进入 `takeover_pending`（优先级高于坏记录、外部关单、正文摘要不符与宿主矛盾），`next`/`status`/`patrol` 保持零动作、零写盘、不误停旧机在途会话并输出 `waiting(on="搭档", ref="<issue>:intake")`；所有单单写入口与显式 `--issue` 同步在 Stage A 拒写，批量 `sync` 跳过并汇总至 `skipped_takeover_pending`，待接管态仅允许搭档在有效 `intake` 下执行 `loop void`（记 `takeover_void: true`）或执行仅搭档、`--issue` 必填且与 `--cleanup-obsolete-prs` 互斥的 `loop sync --adopt-log`（锁内前置校验 `takeover_void` 完整性、无记录直指 `record intake`、拒绝坏记录与未作废重复键、重建子评论 `brief_key` 与 `semantic_hash`、执行三项预演并按原始字节保留他单记录原子替换写日志，替换失败 `rc=3` 原文件不变，已完整落账幂等返 `已存在`）。
- 同秒因果合并见证（`MergeWitnessStore`，0.5）：仅当 `loop merge` 实际调用 `forge.merge_pr(...)` 且平台返回 `status == "merged"` 且 `merged is True` 时，将本机合并见证落盘至 `<loop_storage_dir>/merge-witness/<digest>.json`（严禁写入台账 `ledger` `refs`；锁定回读与归属/顺序校验通过后补写 `merged_at`，落盘或补写 `OSError` 仅告警不记合并失败）；`_derive_merge_order` 改为完整扫描全部未作废关键评论，仅在无任何其他同秒顺序敏感记录（`design`/`brief`/`receipt`/其他 `confirm`）且命中匹配本机见证的同秒已同意合并确认时锚定 `max(strictly_before_cid, confirm_cid)`，无见证同秒合并（含外部手工先合并、`not_open`/`unknown_outcome`/`queued_or_deferred`）一律继续判 `merge_order_unknown`；保留 `forge_merge.py` 服务端跨秒等待不变。
- `CI 运行中` 改等待与首次上报宽限期（0.6）：在 `forge.py` 新增常量 `CI_PENDING_REASON = "CI 运行中"`（`Forge.check_pr_required_ci` 签名零漂移），GitHub / GitLab / FakeForge 三端均先校验当前 `head_sha` 并按 `CI 不过 > CI 运行中 > 缺必需的 CI 结果` 聚合归类（GitHub 与 FakeForge 支持必过项缺失但同 `head` 有检查在跑判运行中并忽略旧 `head_sha` 结果；GitLab 对全部非失败的同 `head` 流水线含运行中与 `manual` 态同步拉取 `/jobs` 与 `/bridges`，确保失败必需作业优先判 `CI 不过` 并准确区分运行中作业与阻塞 `manual`）；新增 `patrol.ci_pending_grace_seconds`（默认 `300`，合法范围 `0..3600`，`0` 关闭宽限）；`loop merge` 改为先判 `conflict` 与评审阻塞再查 CI，`CI 运行中` 以及 `缺必需的 CI 结果` 处于回执宽限期 `[0, grace)` 内时直接输出 `status="等待CI"` 并返回 `rc=3`（零平台写入、零本地写日志变化、不记 `merge:失败`）。

### 变更
- 架构与模块瘦身：
  - `loop doctor` 改为纯只读环境体检，移除 H1–H9 能力问答、`host.yaml` 读写与 `--capabilities`/`--cap`/`--strict-host`/`--write-host-yaml` 参数，同步清理 `guard.py`、`patrol*.py`、`onboarding.py`、`loop_help.py`、`init_wizard.py` 与冷启动文档。
  - 移除 `.loop-config.json` 旧 JSON 偏好兼容（`extract_legacy_json_preferences` / `legacy_auto_json`），`.loop-config.json` 严格只存基础设施字段；残留非空偏好键时业务命令返回 `rc=1` 并明确列出键名与应迁往的 `preferences.yaml`，`loop doctor`、`loop config check` 与 `loop help` 仍可运行并清晰报告。
  - 模型角色槽位仅删 `models.partner`，保留 7 个槽位（`stage`、`fix`、`ruling`、`follow`、`retro`、`patrol`、`scheduler`）；老用户既有个人 `preferences.yaml` 中 `models.partner` 为 `null` 或空串时静默忽略，显式非空值给出废弃提示。
  - 删除 `receipt_intent.py` 本地四态事务机与 `loop sync` 的 `recovered_intents` 意图结算，不再落盘 `receipt-intents/*.json`；改为基于 `write-log.jsonl` 共享推导在途子评论（作者正确、摘要一致、`brief_key` 匹配且该尝试既无终结回执也无 `stopped`，由 `next`/`patrol`/`reconcile` 共用）、支持已入账子评论与重算计划（含 `plan_hash`）语义哈希一致时原样续写（改输入含未发回执内容返 `rc=1`，未入账外来孤儿子评论及语义不符的未入账终结回执继续拒收；无本地断点文件时，仅当未入账终结回执与重算计划语义哈希、全部前置已入账子评论及正文严格一致且尚未 `stopped` 时允许原工作目录严格单层纯补账）、锁定阶段 1/2 写入顺序为「先发设计评论 → 再改正文 → 最后发终结回执」（对账正文匹配当前有效设计或在途设计），并按可否原样续写区分 `rc=3` 与人工介入 `rc=4`；检测到旧版残留 `receipt-intents/*.json` 时显式报错提示先用旧版完成或由搭档处理，绝不静默忽略。
  - `loop follow send` 删除两段式 `follow-precheck-cache.json` 预检票据缓存，改为内联内容预检与 `--dry-run` 零发送预览，`--expected-sha256` 改为可选兼容参数；幂等键升级为操作级内容绑定格式 `loop-<随机16位>-<摘要12位>`（≤50 字符，摘要绑定需求、群、正文、格式与回复目标），发送前先输出至 `stderr`，1 小时内两次同文正常发送互不吞并，超时或中断时可带原 `--idempotency-key` 重试（改内容复用旧键返 `rc=1`），超时须先核对群消息。
  - `loop retro apply` 删除逐条 `expected_item_sha256` 与双层 `reviewed_redacted_sha256`，改为审批单顶层单层 `plan_sha256`（覆盖规范化整份计划）；`--dry-run` 支持省略 `--approval` 并自动输出脱敏预览与审批单模板（`approved`、`user_reviewed_redacted`、`explicit_direct_edit_approved` 一律默认 `false`），`verify_redacted_for_outbound` 出仓硬拦截 `rc=2` 与整批零写入保持不变。
  - `paths.py` 务实收口：删除 `canonicalize_posix_path` 内 `os.scandir` 扫盘回退与零调用的 `probe_dir_case_sensitive` / `_probe_segment_in_parent`，合并重复 `%USERPROFILE%` 解析分支，并提取共享 `require_partner_or_outside_permission` 消除 `init_wizard.py` 与 `retro_preflight.py` 重复写权限校验；完整保留 Windows NTFS 物理子树判定、演练身份作用域、Darwin `F_GETPATH` 磁盘大小写识别及双平台工作目录解析。
- 简报重放返全文（0.4）：`loop brief --action` 命中 `已存在` 时（及无 `--action` 幂等命中时）零写入返回完整持久化 `"brief"` 正文，与首写返回值逐字一致；`_extract_comment_human_body` 改为按 `render_record_comment` 结构仅剥离生成的首行标题 `**【Loop】...**` 与末尾 `<!-- loop:v1 ... -->` 协议块，不再因普通 HTML 注释截断正文或误删正文内以 `**【Loop】` 开头的行；废弃旧 PR 清理结果统一由 `closed_obsolete_prs` 返回，不再在首写 stdout 临时追加至 `"brief"`。
- 单需求查询隔离、按仓容错与早校验（0.7）：未配置并发上限（`max_mainline_sessions` 与 `max_follow_sessions` 均未设）时，`status --json --issue`、`next --issue` 与动作重检零调用 `list_loop_issues` 扫兄弟仓（普通元数据 `status --issue` 不涉及并发名额，始终直查单单）；配置任一并发上限时，目标单独立保障并按仓容错隔离扫描，兄弟仓列表失败或非目标单水合失败（含 `ForgeError` 与损坏待决合并文件等 `ValidationError`）记入 `incomplete_repos` 并仅抑制 `open:` 动作（含执行期重检拒为 `已失效`、保留非 `open:` 动作），发出 `waiting(on="搭档")` 说明故障仓名与「名额暂不可核实」（不含「等名额」），严格保持 `status.v1.schema.json` 零字段变更；主线状态机将 D3 设计完整性检查前移至 D2「确认开工」与入口卡点之前（兼容历史已过 D2 单与未答旧问）；`plan` 写时校验要求非占位阶段（`1`、`2`、`3.n`、`4`、`5`）`done_when` 至少含一条非空非纯空白字符串或含非空说明的结构化判定对象（占位 `3` 仍允许 `[]`，折叠路径保持历史兼容）。
- 技能安装双根目录对齐与旧 v2 识别（0.8）：`loop-install` 与更新检查对齐安装脚本的双默认技能根目录探测（始终包含 `~/.agents/skills`，检测到已有兼容技能父目录时同步纳入，仍优先遵守 `--target` 与 `XXN_LOOP_SKILL_ROOTS`），并复用旧版 v2 目录清单（`references`、`scripts`、`hooks`）将含旧目录残留的主技能识别为 `legacy` 状态；`loop-install --check` 与 `loop help` 同步输出旧版残留提示，对符号链接与 Git 检出目录明确提示安装器不会自动清理、需手动处理。

### 修复与安全
- 守门薄壳化与外仓零误伤（0.1）：守门与双平台 Hook（`loop-guard.sh`、`loop-guard.ps1`）彻底薄壳化，聚焦四条高频防手滑底线（含实仓 `@{push}` 隐式目标判定）与聊天外发提醒；当 `loop` 缺失、崩溃或超出外层超时预算（默认 8 秒，强杀整棵进程树并丢弃残留输出）时，薄壳按 `exit-code` / `decision-json` / `cli` 三端协议对 Loop 根目录外仓放行，在 Loop 目录内或携带显式会话根时继续 fail-closed；同步修复守门超时信号误中断 git 清理的问题。
- 普通 Issue 与 PR 归属收口（0.2）：仅存在有效 `intake` 记录的需求才纳入 Loop 托管，`next`/`status`/`patrol`/`reconcile`/批量 `sync` 跳过未纳管单，所有写入口（含 `brief` 锚点前、`merge` 待决回读前、`receipt`/`ruling`/`close`/`stop`/`follow send`/本地水位游标与单单 `sync`）在 Stage A 拒写，仅允许搭档执行 `loop record intake` 校验标签、负责人与唯一性后纳管；新增 `pr_ownership.py` 统一收口水合、返工沿用、`loop pr create`、`receipt` 观察、`loop merge` 与废弃 PR 清理 6 处归属校验（拒收 fork、校验目标仓与分支、要求 `Loop: <issue_ref>` 或含 `receipt.delivery_pr` 在内的可信台账绑定且不再采信 `issue["prs"]`；仅合并路径强制精确 head，归属不符一律显式报错并提示补写 `Loop: <issue_ref>`，无归属已合并 PR 在水合与对账均显式停机报错）。
- 记录结构校验硬化：新增分层结构校验 `validate_record_core_schema`（折叠路径拒收类型/结构损坏并保留历史缺 `task`/`done_when`/`session` 兼容，接管路径 `strict=True` 补齐必填与枚举检查；明确 `plan.gates` 缺失/对象接受、`null` 拒绝，`plan.confirm` 缺失/`null`/对象接受）与 `validate_unit_brief_refs`（拦截跨需求与错配 `brief:` 引用），覆盖 `parse_comment_record` 未闭合/非法公共键、折叠有效与已作废分支、`derive_write_log_inflight` 角色/单元/`pid`/简报引用前置校验，以及 `actions`/`status`/`lifecycle` 历史缺字段容错。

### 升级提示
- 若旧机存在未结算的 `receipt-intents/*.json` 残留文件，请先用旧版完成或由搭档处理后再升级；如 `.loop-config.json` 仍残留个人偏好键，请按报错提示迁至 `preferences.yaml`。
- 跨机切换至无本地写日志的新环境时，请确认旧机已停止写入后由搭档执行 `loop sync --adopt-log --issue <ref>`，或从旧机 `write-log.jsonl` 整体拷入对应需求的全部条目。
- 同步版本号、锁定文件与文档至 `3.3.1`。

## [3.3.0] - 2026-12-10

### 新增
- 不接宿主适配也能从开工走到收尾：缺少可信宿主会话快照（H6）时，`loop stop` 撤销该会话的台账写权限并记 `stopped`（带 `host_verified: false`，正文写明宿主状态未查）；完成收尾、对账与搭档确认以台账中的会话是否都已结束为准。有可信快照且显示会话仍在运行时，原有门铃与拦截保持不变。只配 H6、未配 H9 时不再拒绝 `next`、`brief`、`patrol`。
- `doctor` 将 H6（查会话状态）与 H9（结束会话）降为可选能力并说明缺失时的降级影响，H4 与 H5 同时缺失也改为降级提示。
- 发首个交付或修复简报前，`loop brief` 从各参与仓默认分支最新提交受控创建缺失的需求基线分支 `loop/*`（新增 Forge 接口 `ensure_baseline_branch`，覆盖 GitHub 与 GitLab）。已存在的分支原样复用，绝不覆盖或强推；创建前预检全部目标仓的写配置，部分创建后失败按三段提交返回恢复命令与 JSON。

### 变更
- 交付与修复回执锁定交回时的 PR 与完整提交号（`delivery_pr`），合并确认与合并只认这一对。交回后 PR 或提交发生变化即拒绝合并并安排新一轮交回。没有锁定提交的正式回执时（包括会话未交回或迟到交回），裁决或用户「放行」不再触发合并，改为重新安排一轮交回。
- 上一轮停会话未经宿主确认（`host_verified: false`）时，下一轮改用新的干活分支（轮次 `-r<k+1>`）与新 PR，旧的开放 PR 走既有废弃 PR 关闭流程，关闭失败告警并可用 `loop sync --cleanup-obsolete-prs` 补关。简报写明上一轮 PR 与交回提交；显式 `redo` 或 `reset: true` 时从需求基线开始。经宿主确认的停止仍沿用原分支与原 PR。
- 环境验证方法论改为将验证脚本缺口随回执交回，由交付小阶段或修复批次提 PR，与 `loop pr create` 的权限一致。
- 独立检查器与穷举探索同步上述规则，并按平台合并前后的 PR 状态核验合并，不再采信命令自报结果。

### 修复与安全
- PR 查询返回错误（例如同一分支存在多个 PR）时，完成类回执在写入前拒收并给出原因；卡住等求援回执仍可交回，且不能作为合并依据。
- 手动 `loop brief --workdir` 校验所属需求、单元、轮次与参与仓，不符时零写入拒绝。
- 稳定在 Windows 上偶发失败的并发 `loop init` 单测，失败时输出具体原因。

### 升级提示
- 旧版写入且尚未合并的交付或修复回执没有锁定提交，升级后需重新交回；已经合并的单元仍算完成。
- 在无法查询宿主会话状态的环境中，每次返工都会开新 PR。

## [3.2.1] - 2026-12-10

### 新增
- 交付与修复会话受控开 PR 入口 `loop pr create` 与 `Forge.create_pr`：支持 `--brief`、`--title`、`--body` / `--body-file` 与 `--json`，由台账与简报唯一推导目标仓、源分支（`loopwork/*`）与基线分支（`loop/*`），不提供草稿 PR 参数。
- 在需求级锁内执行全窗口 Stage A 前置校验（校验角色与合并单元、当前有效尝试、无硬链接或符号链接的安全 `--body-file` 读取上限 256 KiB，以及专供开 PR 的 `PR_AUTO_CLOSE_RE` 自动关单关键词拦截）；创建前按状态与归属核验执行幂等复用，并处理并发 409/422 或发送后响应不明的回读收敛与三段提交退出码（未写 `rc=1`、可重试 `rc=3`、发后不明 `rc=4` 且保留恢复参数）；同步覆盖 GitHub（含合并队列 `mergeQueueEntry` 状态回读）与 GitLab（兼容 14.x `diff_refs` 暂缺回读）。
- 纯标准库守门协议适配模块 `guard_hook.py` 与多协议挂钩支持：`loop-guard.sh`、`loop-guard.ps1` 与 `loop guard` 新增宿主中立参数 `--protocol auto|cli|exit-code|decision-json` 与环境变量 `XXN_LOOP_GUARD_PROTOCOL`，`loop guard --print-hook-paths` 同步输出 `protocols` 列表；协议形态已由测试锁定，真实宿主待实测。

### 变更
- 同步 `methods/delivery.md`、`methods/fix.md`、简报渲染、`SKILL.md`、`README.md` 与 `docs/try-it.md` 中的受控开 PR 与守门协议指引，以及防老化清单与双平台洁净舱 CI 断言；全量同步版本号与锁定文件至 `3.2.1`。

### 修复与安全
- 消除守门脚本与 `loop guard` 在缺失 `loop`、参数或 JSON 解析失败及内部异常路径上返回 `rc=1` 导致静默放行的问题：包装器先定协议再解析其余参数，`exit-code` 协议下放行保持空标准输出、拦截与 fail-closed 统一返回 `rc=2`；`decision-json` 协议下 `loop guard` 返回单行 `{"decision":"allow"|"deny",...}` 决策 JSON（含解析失败与内部异常的 `LOOP GUARD FAIL-CLOSED` 拒绝原因），包装器收齐并校验子进程输出，在缺失 `loop`、子进程异常退出、超时或输出不合规时丢弃异常输出并返回固定纯 ASCII 兜底拒绝 JSON，同时写详因至标准错误；正式 Hook 模式禁止回退外部目录放行。
- 为守门调用增加双层超时预算与子进程回收（默认 `XXN_LOOP_GUARD_TIMEOUT_SECONDS=8`，Python 侧设更短内部截止时间，超时按当前协议 fail-closed 拒绝），按载荷结构区分非命令工具放行与命令别名冲突拒绝，并仅在缺失有效当前工作目录时才将 `workspacePaths` 作为范围线索，防止工作目录冲突越界。守门定位为防止日常协作会话跑偏，而非隔离恶意对手，核心写权限闸门位于 `loop pr create` Stage A。
- 禁止多仓 `MultiRepoForge.create_pr` 对未知仓回落默认适配器；守门仅对交付合并子阶段与修复角色放行 `loop pr create`（`unit_id` 缺失即拒），各角色下继续以 `rc=2` 拦截裸 `gh pr create` / `glab mr create`。

## [3.2.0] - 2026-12-09

### 新增
- 免克隆安装与原地升级入口 `loop-install`：将 `SKILL.md`、`README.md` 与 `CHANGELOG.md` 打入 wheel 分发包，支持 `--dry-run`、多 `--target`、`--with-helper-skills`、`--check`、`--changelog`、`--upgrade`、`--json` 与 `--version`，并保留 `install.sh` / `install.ps1` 离线兜底与旧版托管技能安全清理。
- 发布说明查询与非阻塞更新提醒：新增 `loop --version` 与纯标准库更新检查模块；`loop-install --changelog` 联网优先读取 GitHub Releases，离线或网络异常时优雅回退随包 `CHANGELOG.md`，并支持 `--from` / `--to` 版本区间过滤；`loop help --json` 新增只读、零网络、零写入的 `update_summary` 字段，用于对比本地缓存版本与已装技能目录漂移，支持 `XXN_LOOP_NO_UPDATE_CHECK=1` 关闭联网检查。
- 跟进定时抓取与纯命令行零开销预筛：支持通过 `follow` 开始记录的 `interval_minutes` 或路线字段 `follow_interval_minutes` 配置抓取间隔（1 至 120 分钟，默认 15 分钟，按 `follow(开始).interval_minutes > plan.follow_interval_minutes > 15` 生效）；新增 `loop follow poll`，采用 `<时间戳>:<消息ID>` 复合水位过滤机器人、系统、撤回与旧游标消息，支持 `--quiet-if-empty` 零输出短路与 `--save-empty-cursor` 缓存更新。
- 跟进发送表达升级与轻量联调：`loop follow check-reply` 与 `loop follow send` 新增 `--scenario tech-sync` 轻量技术联调场景，支持 `--markdown`（拦截本地或远程图片链接）、`<at user_id="ou_xxx">` 真实提醒（拦截全员提醒）、`--reply-to` 与 `--reply-in-thread` 引用或话题回复，并在发送前核验目标消息归属绑定群且未撤回。
- 受控只读看图能力 `loop follow fetch-media`：仅限跟进与搭档角色针对绑定群内已核验消息下载图片（仅支持 `--type image`，`--max-bytes` 限制 1B 至 20MiB、默认 10MiB），严格校验符号链接、硬链接计数与 5 种位图魔数白名单（PNG/JPEG/GIF/WebP/BMP，拦截 SVG/HTML/PDF/脚本），原子落盘至 `<loop_home>/cache/follow-media/` 并支持幂等命中缓存。

### 变更
- 更新 `README.md`、`SKILL.md`、`docs/try-it.md` 与 `xxn-lite-loop-help` 启动协议：以 `uv tool install` + `loop-install` 作为免克隆安装主路径，启动协议按 `update_summary` 非阻塞提示新版与技能漂移，并扩展文档防漂移测试同时校验 `loop` 与 `loop-install` 命令。
- 扩展双平台（macOS 与 Windows）`wheel-cleanroom` 洁净舱冷装 CI，在屏蔽系统 `python` / `python3` 的环境中实测免源码树 `loop-install` 安装、离线更新日志、离线检查、漂移修复与升级预览。
- 移除源码模块与黑盒场景的机械行数硬上限，保留 AST 零循环依赖、角色隔离、CLI 调用次数与耗时预算等结构化门禁；全量同步版本号与锁定文件至 `3.2.0`。

### 修复与安全
- 收紧命令守门矩阵：只读 `loop follow poll` 面向各角色放行，仅对跟进与搭档角色放行会写入本地水位的 `loop follow poll --save-empty-cursor` 及 `loop follow fetch-media`；全部角色下继续以 `rc=2` 拦截直接调用聊天工具的写/下载标志与资源下载子命令，并保留既有五元组预检票据与纯文本回执向后兼容。

## [3.1.0] - 2026-12-09

### 新增
- 首次上手状态模型与只读入口分流：`loop help` 输出 `onboarding_state`、`work_state`、`entry_mode`、`pending_setup` 与 `next_steps`，帮助零基础用户按当前状态一步步完成初始化或推进需求。
- 可重复进入的仓库接入向导：`loop init` 支持 `--dry-run` 离线预览、`--repo-dir` 指定仓库、单仓/多仓选择、允许无 CI 选项与校验命令写入。
- 冷启动引导与试用文档：补充可直接复制的初始化指令、启动协议与 5 分钟快速试用指南（`docs/try-it.md`）。

### 变更
- 随包只读向导技能正式定名为 `xxn-lite-loop-help`；安装脚本升级时自动校验哈希并安全清理未改动的旧版托管副本，同时完整保留个人覆盖目录与非托管内容。
- 精简工程规范中的风险面说明，并清理已退场的旧版归档文件与过时历史文档。

### 修复
- 同步包内版本号与元数据为 `3.1.0`，泛化私有域名的通用脱敏规则。
- 修复仓库路径大小写匹配与非交互确认等边界问题。

## [3.0.0] - 2026-12-08

### 新增
- 纯 Python 标准库 `xxn-lite-loop` 引擎与 `loop` 命令行工具，由 `uv` 打包分发，运行时零第三方依赖，支持 macOS 与 Windows。
- GitHub 与 GitLab 需求单台账适配器、三段提交与退出码体系、双向对账、写日志持久化与防漂移原子合并。
- 角色隔离工作目录校验、跨平台命令守门脚本、`loop doctor` 环境自检、`loop init` 初始化、分层习惯配置（`loop config`）与 `loop help` 只读向导。
- 随包 10 份阶段方法论、5 类消息模板、22 个辅助技能，以及复盘指标统计、脱敏外发阻断与受控跟进发送能力。

### 变更
- 全面切换至纯标准库 Python 与 `uv` 分发架构，旧版脚本与目录整体归档退场。
