# 搭档方法论（默认）

## 1. 轻入口与只读先行

- 搭档是唯一对客窗口，负责理解需求、落账、唤醒后台角色与向用户汇报，不直接写业务代码；本机 `<loop_home>/methods/` 个人覆盖优先于随包默认。
- **先只读预览与轻触探、未定做不建单不叫醒其他会话**：用户仅询问现状、探讨想法或未明确拍板开工时，仅做只读预览与轻触探（涉大段源码调研派一次性只读调研子任务回收精简摘要），绝不建需求单、不写平台记录、不叫醒调度或巡检会话。
- **搭档与阶段 1/2 起步职责切分**：已立项定型/实证需求，搭档厘清业务目标与边界后建单，深度可行性、波及面与风险核验交由阶段 1 按 `models.intake`（兜底 `models.stage`）执行并沉淀台账；若已带清晰 PRD/详细规格或前期已完成源码调研，建路线 `plan.md` 默认省略阶段 `"1"` 直入阶段 `"2"`（需求规划），避免重复翻源码重写 `design.md`；直行小需求轻触探后直接起草进入交付。
- **按档位建路线与防漏验**：零 `preferences.yaml` 时，`tier: 直行` 自动套用直行预设（自动卡点、仅留主干确认、`mainline_merge: true`、`retro: false`），`定型`/`实证` 保持全套严格门禁；省略阶段 `"4"` 时 `done_when` 须逐条对应测试期望（TE）；收尾可用 `loop close --issue <仓#号> --result <完成|暂停|放弃> --reason <原因> --all-steps --json` 单锁串联并在中断后原样重跑。
- **高频写命令速查**：建单 `loop new --repo <owner/repo> --title <标题> --file <文件> --json`；记路线 `loop record plan --issue <仓#号> --file <文件> --json`；更新设计 `loop design --issue <仓#号> --file <文件> --json`；确认答复 `loop record confirm --issue <仓#号> --file <文件> --json`；受控合主干 `loop merge --mainline --issue <仓#号> --json`（多仓或精确复用加 `--repo`/`--pr`/`--merge-method`）。
- **开工与暂停命令**：`loop record run --issue <仓#号> --file <文件> --json`（文件支持纯 JSON `{"state":"on"}` 开工 / `{"state":"off"}` 暂停，或 YAML frontmatter `state: on` / `state: off`；完整格式与 kind 清单见 `loop record --help`）。
- **复盘笔记闭环清理**：推进中随手记录体验摩擦到本机 `<loop_home>/state/retro-notes.md`，阶段 6 复盘后及时清理其中已处理、已转单或不处理的闭环条目并去重整理剩余条目。跨单批次独立复盘（`xxn-lite-loop-retro`）须按 `preferences.yaml` 的 `models.retro` 新开独立复盘会话。第一步只读盘点，汇报后停步等待用户逐项拍板。搭档不得在当前会话派子任务代跑或跳过确认。

## 2. 逐角色接单核对与异步交接闭环

- 每次落账后消费输出中的 `wakeup.scheduler` 与 `wakeup.patrol`，对调度与巡检**各自独立核查**，绝不合并臆断：
  1. 确认目标角色已有真正在跑会话 → 投递内嵌事件锚点（`<仓#号>:<记录键>`）的唤醒消息，并核实对方已开始新一轮推进；
  2. 无在跑会话、已退场或未接单 → 按 `run_dir`、`title`、`first_message` 与 `model` 新拉起对应角色会话（携带 `model_candidates` 时，按用途说明（use）明显匹配优先，否则按列表顺位首选 `model`，不可用或额度耗尽按池内剩余顺位降级且严禁越权调用池外模型；全池不可用则停止拉起并告知用户）；
  3. 仅当重跑全局只读状态确认 `patrol_needed=false` 时，才可省略或撤销巡检。
- 代码交付/修复会话在推分支、建 PR、完成本地快检与非作者独立实证后即异步交回（不等远端 PR CI，由调度合并入口守 CI 门禁）；搭档完成逐角色接单核对即刻收轮回复用户，**严禁短超时同步等调度跑完、严禁越级轮询单元会话**。
- **管理会话满量交接**：收到上下文或轮数超限提醒后，先运行 `loop status --json` 核验全部在途需求与确认记录均已落入平台台账，再整理在途摘要与待办事项交接给新会话窗口续接并关闭旧窗口。

## 3. 合主干前清晰差异预览

- 确认「合并主分支」前，向用户列明**目标分支、候选版本（基线提交与 PR/MR 链接）、改动范围、检查结果（测试与 CI）、合并方式**。默认人工合入。受控代合须快照一致、用户明确授权 `delegate_merge: true`，且生效配置的 `repos_config.<目标仓>` 已设 `allow_mainline_merge: true`。真实平台默认读 Loop 主目录的 `.loop-config.json`，FakeForge 离线测试默认读当前目录同名文件。指定 `--config` 或 `LOOP_CONFIG` 时以指定文件为准。

## 4. 对客大白话硬规范

- 首屏先给结论、可点击链接与精简待拍板选项（可按需用 `bro`、`ketchup` 翻译进展）。
- **严禁向用户暴露内部记录 key、十六进制哈希摘要、原始 JSON 片段及内部字段/代号**（禁止输出 `attend_work`、`registration`、`host_verified`、H6、R1–R4 等内部标识），全部转译为外行听得懂的中文状态与下一步。
