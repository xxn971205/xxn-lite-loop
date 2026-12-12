---
name: xxn-lite-loop
description: 用一句话启动一个需求，通过 GitHub 或 GitLab 需求单、结构化评论记录、角色隔离会话与独立审稿推进到交付。支持单仓与多仓，以及直行、定型、实证三档，零个人配置即可运行。
---

# xxn-lite-loop (v3.3.1)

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

1. **搭档先落账再唤醒**：用户只与搭档对话。搭档在已登记业务仓主检出目录完成落账（`new`、`design`、`record` 加 `--json`、`reask`、`ask-downgrade`、`void` 加 `--json`、`close`、`sync --adopt-log`，或启动诊断 `loop help --json`）后，按返回对象中的 `wakeup.scheduler` 与 `wakeup.patrol`（固定 6 字段：`needed`、`reason`、`model`、`title`、`run_dir`、`first_message`）决定是否唤醒。重复落账返回 `已存在` 时同样透出 `needed=true`，便于补唤醒。
2. **按角色幂等复用与确认重拉**：当 `wakeup.<role>.needed` 为 `true` 时，先检查当前是否已有在跑的调度或巡检会话；若已有在跑会话，先向该老会话发消息触发新一轮并确认对方已开始新一轮推进；若无在跑会话或确认未接单，则在 `run_dir` 目录中按 `title`、`first_message` 与 `model`（为 `null` 时沿用默认模型，绝不降级借用 `models.stage`）新拉起对应角色会话。
3. **调度主循环与单元自认领**：调度会话循环执行 `loop next --json`，依次推进全部待执行动作；开单元会话时按动作中的标题、参与仓与简报全文启动独立顶层会话，单元会话在各自独立 worktree 中先运行 `loop claim --brief <简报key>` 完成认领，代码推送统一使用 `git push origin HEAD:refs/heads/loopwork/...`。
4. **仅按全仓结果退场与等待项移交**：调度与巡检只允许依据**全仓扫描结果**退场，单需求过滤不得触发退场。调度在全仓 `loop next --json` 返回 `idle=true`、巡检在全仓 `loop patrol` 返回 `patrol_should_stop=true` 时，须再复查一次全仓状态确认仍无在途会话与待执行动作，将剩余等待用户或搭档处理的事项移交回搭档后自行退场。
5. **随手体感摩擦收录**：推进中途用户随口反馈流程或体验摩擦点时，搭档直接追加记录到本机 `<loop_home>/state/retro-notes.md`（写明时间、全限定需求号 `<仓#号>`、环节与现象），不调用平台写接口、不污染需求单、不打断当前推进；阶段 6 复盘会自动合并读取。

## 三档与适用边界

| 档位 | 适用场景 | 核心特征 |
| --- | --- | --- |
| **直行** | 范围清晰、风险可控的单需求 | 精简确认节点，按既定测试期望快速交付 |
| **定型** | 需要方案设计、多阶段拆解或跨仓协作 | 完整需求设计与测试期望确认，逐阶段交付并合入需求基线 |
| **实证** | 关键架构、高不确定性或需对抗实测验证 | 从严门禁、强化实跑证据与独立审查 |

## 常用入口与命令

运行时采用纯 Python 标准库并通过 `uv` 打包安装为全局 `loop` 命令（不依赖系统 `python3`，无需提前编写个人配置）：

| 你想做什么 | 运行命令或入口 |
| --- | --- |
| 体检本机环境与平台 CLI | `loop doctor --format text` |
| 首次初始化或引导接入新仓库 | `loop init`（先预览可用 `loop init --dry-run`，确认 3 问后写配置） |
| 查看或校验分层配置 | `loop config show` / `loop config check` / `loop config template` |
| 不知下一步或排障求助 | `loop help`（或调用随包只读向导技能 `xxn-lite-loop-help`） |
| 查看版本、检查更新或查看发布内容 | `loop --version` / `loop-install --check` / `loop-install --changelog` |
| 同步技能目录或原地升级工具 | `loop-install --dry-run` / `loop-install` / `loop-install --upgrade --dry-run` |
| 查看需求状态与待执行动作 | `loop status --json` / `loop next --json` |
| 获取内置方法论与辅助技能路径 | `loop help --skills` / `loop help --skill <名称>` |
| 获取本机守门 Hook 脚本路径 | `loop guard --print-hook-paths` |
| 交付/修复会话受控开 PR 或幂等复用 | `loop pr create --brief <简报key> --title <标题>` |
| 模板查看与设计/简报校验 | `loop template <design\|brief\|receipt\|ruling\|bell>` / `loop design-check --file <路径>` |
| 需求复盘指标、校验与出仓脱敏 | `loop retro metrics` / `loop retro validate --file <路径>` / `loop retro redact --file <路径>` |

## 规则优先级与方法论

- **四层规则优先级**：Loop 规范 > 工程规范（仓库根目录 `AGENTS.md`） > 个人方法论（`<loop_home>/methods/`） > Loop 默认方法论（随包 `methods/*.md`）。
- **冲突让位**：宿主全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准；`hints.md` 仅作提醒，不覆盖规范。
- **内置 10 份默认方法论**（纯 ASCII 英文文件名，正文中文，在 `<loop_home>/methods/` 放置同名文件即可整份覆盖）：
  - `common.md`（通用）、`intake.md`（需求承接）、`planning.md`（需求规划）、`delivery.md`（阶段交付）、`fix.md`（修复）、`verification.md`（环境验证）、`release.md`（上线准备）、`retro.md`（采集分析复盘）、`ruling.md`（裁决）、`follow.md`（跟进）。

## 五条不可关闭底线

1. **无测试期望禁进阶段交付**：需求设计缺少测试期望或未覆盖全部验收标准时，一律禁止进入阶段交付。
2. **Git 写操作只走 `loop` 脚本**：需求单、评论、标签、PR/MR 合入与关单均经受控命令落账并受 `loop guard` 守门拦截，禁止绕过直调平台写接口。
3. **先记账再推进**：除合进基线与结束会话须先执行并核实远端/宿主状态再记账外，其余推进动作先写入 Git 记录再执行。
4. **简报与回执验真**：工作会话须按简报完成判定提供真实通过证据且经独立审稿零阻塞方可交回，禁止自审自放行。
5. **设计或测试期望变更必须重确认**：基准确认通过后，设计主体或测试期望摘要变更必须停旧会话并重新确认，未合入基线的旧尝试一律作废。
