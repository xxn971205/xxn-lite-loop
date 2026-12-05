我是总镖头。你是 xxn-lite-loop 的长程主控。先读 ~/.agents/skills/xxn-long-horizon/references/controller.md 并按它执行，再按本文件的项目约定执行。

## 项目

- 路径、默认分支、forge 与仓库：`/Users/zhangxinwei/soft/ideaproject/xxn/xxn-lite-loop` / `main` / `github` `github.com/xxn971205/xxn-lite-loop`
- 目标：将《xxn-lite-loop 整体设计》（飞书 docx `Qe8NdLQnOoi8Icxpm0Zcdzy4nxf`，定稿 `rev 1218`）定稿的新 Loop 落地为可日常使用的正式产品版本——Python + `uv` 双平台（Windows / macOS，不依赖系统 `python3`）安装运行，GitHub（`gh`）与 GitLab（`glab`）双平台通吃，适配任意满足 5.4 要求的宿主（协议层不写特定宿主调用对照表），零个人配置（不依赖 `pstack-t3` 或任何个人配置）完整可跑，以原型 `/Users/zhangxinwei/soft/ideaproject/xxn/loop-proto-scratch`（提交 `6e0606c0b905c3ed5a8a7d8180a1450038584f65`）为起点重构不重写，最终通过 5.12 实战演练与总镖头真机试手验收。
- 项目规则文件（阶段主控必须读）：无（仓库无 `AGENTS.md` / `CLAUDE.md` / `GEMINI.md`；规则源以 `~/.claude/pstack-t3.md`、`poteto-mode` 及本文件为准）。
- 规格基线（冲突时按从上到下优先）：
  1. 第 3 章（含 3.4 决定清单 1–45 条）与原有 4 张画板（已定，不得偏离）。
  2. 第 5 章（5.1–5.12，含图 4～图 9）不变式与面向用户规则（已定，飞书定稿 `rev 1218`；本地只读导出快照 `/Users/zhangxinwei/soft/ideaproject/xxn/xxn-lite-loop/.audit/design/ch5-r5-final.md`；需求文档 `/Users/zhangxinwei/soft/ideaproject/xxn/xxn-lite-loop/.audit/design/impl-brief.md`）。
  3. 原型门禁基线：`/Users/zhangxinwei/soft/ideaproject/xxn/loop-proto-scratch` 提交 `6e0606c`（174 场景 PASS、305 独立检查器反例 OK、72 检查点 / 9,105 状态穷举全达 `loop:已结束` / 0 告警）。
  4. 原型代码仅作重构起点；原型与第 5 章不变式冲突时改代码不改不变式。
- **重要现场保护（工作区隔离硬约束）**：项目根目录 `/Users/zhangxinwei/soft/ideaproject/xxn/xxn-lite-loop` 当前保留 `proto/single-loop` 分支及未跟踪的历史/审计目录（`docs/cleanroom/`、`docs/rethink/`、`docs/single-loop/`、`.audit/`）。长程主控与所有阶段主控**严禁**在项目根目录切分支，**严禁**读取、改动、删除或提交上述历史/审计目录（仅允许只读引用已定稿的 `.audit/design/ch5-r5-final.md` 与 `.audit/design/impl-brief.md`）。拉起任何阶段主控线程时，一律使用 `workspaceStrategy: { type: "worktree", baseRef: "origin/main", startFromOrigin: true }` 在干净 `origin/main` worktree 上工作。

## 需求表

（此表只记启动时的初始级别，运行中若升级以对应 issue 的最新 `grade` 评论为准；需求编号 0–9 对应 GitHub Issue #3–#12。）

| 顺序 | 需求 | 初始级别 | issue | 依赖 |
| --- | --- | --- | --- | --- |
| 0 | 整备：Python + uv 工程骨架、黑盒门禁接入与双平台 CI | 直行 | #3 / https://github.com/xxn971205/xxn-lite-loop/issues/3 | 无 |
| 1 | 核心状态机与记账命令 | 定型 | #4 / https://github.com/xxn971205/xxn-lite-loop/issues/4 | 需求 0 (#3) |
| 2 | 状态接口 `loop status --json` | 直行 | #5 / https://github.com/xxn971205/xxn-lite-loop/issues/5 | 需求 1 (#4) |
| 3 | 真实平台接入层（GitHub `gh` / GitLab `glab`） | 实证 | #6 / https://github.com/xxn971205/xxn-lite-loop/issues/6 | 需求 1 (#4) |
| 4 | 写入权限、守门与宿主自检 | 定型 | #7 / https://github.com/xxn971205/xxn-lite-loop/issues/7 | 需求 1 (#4) |
| — | *里程碑横向体检 1*（只读体检，不建 issue） | *只读体检* | 按 `controller.md` 第 11 条 | 需求 1–4 (#4–#7) |
| 5 | 巡检、跟进与配置 | 定型 | #8 / https://github.com/xxn971205/xxn-lite-loop/issues/8 | 需求 2 (#5)、3 (#6)、4 (#7) 及横向体检 1 |
| 6 | 消息模板与设计文档格式 | 直行 | #9 / https://github.com/xxn971205/xxn-lite-loop/issues/9 | 需求 1 (#4) |
| 7 | 方法论、技能包与深度复盘 | 定型 | #10 / https://github.com/xxn971205/xxn-lite-loop/issues/10 | 需求 2 (#5)、5 (#8)、6 (#9) |
| — | *里程碑横向体检 2*（只读体检，不建 issue） | *只读体检* | 按 `controller.md` 第 11 条 | 需求 5–7 (#8–#10) |
| 8 | 演练准备与真机验收（**真机试手硬门禁**） | 实证 | #11 / https://github.com/xxn971205/xxn-lite-loop/issues/11 | 需求 3 (#6)、4 (#7)、5 (#8)、6 (#9)、7 (#10) 及横向体检 2 |
| 9 | 入口、双平台安装与退场方案 | 直行 | #12 / https://github.com/xxn971205/xxn-lite-loop/issues/12 | 需求 8 (#11) 及总镖头真机试手放行 |

## 门禁

换棒与收尾前按 [`~/.agents/skills/xxn-long-horizon/references/ledger.md`](~/.agents/skills/xxn-long-horizon/references/ledger.md) 运行：

- 拉起前：`python3 ~/.agents/skills/xxn-long-horizon/scripts/gate.py launch --forge github github.com/xxn971205/xxn-lite-loop <issue> --phase <N>`
- 回执前：`python3 ~/.agents/skills/xxn-long-horizon/scripts/gate.py receipt --forge github github.com/xxn971205/xxn-lite-loop <issue> --phase <N>`
- 结单前：`python3 ~/.agents/skills/xxn-long-horizon/scripts/gate.py close --forge github github.com/xxn971205/xxn-lite-loop <issue>`

## 检查与合并

- 快检查（合并前）：由需求 0（#3 整备）落地统一 `uv` 快检查命令（含单测 + 305+ 独立检查器反例 + 双平台路径/Hook/`loop guard` + 核心场景），且每次 PR 在公开仓 GitHub Actions `windows-latest` + `macos-latest` 双平台 2–3 分钟内全绿。整备完成后将具体命令补实到本条。
- 全量检查（需求收尾）：由需求 0（#3 整备）落地统一 `uv` 全量门禁命令（全量 174+ 黑盒场景 + 305+ 独立检查器反例 + 72+ 检查点 / 9,105 状态有界穷举零告警 + 零个人配置环境全通 + 需求 7 起增加 3 类复盘自动化专项场景），并在合入 `main`、改动核心状态机/检查器/路径/Hook/安装脚本或 `workflow_dispatch` 时跑通双平台全量 CI。整备完成后将具体命令补实到本条。
- 公开仓双平台 CI 分层策略：
  - `xxn971205/xxn-lite-loop` 保持 `PUBLIC`（公开仓库），GitHub Actions 标准 `windows-latest` 与 `macos-latest` 免费；
  - PR 跑双平台快门禁（2–3 分钟），合入 `main` / 触核心路径 / 手动触发跑双平台全量重型门禁；
  - 私有演练仓 `xxn-loop-drill` **严禁**挂 macOS/Windows 重型 CI，仅跑轻量 Ubuntu 单测，绝不消耗私有免费额度。
- 要总镖头审的 PR 类别：`无`（项目无 UI）。
- 高危范围（审查分级用，触及以下任一项必须按单一高危职责拆小 PR 送审，基础安全边界与上层接线分离，严禁单 PR 揉入多项高危边界）：
  1. **守门 Hook / `loop guard`**（双外壳命令拦截与只读放行，含 `git push --delete`、`:branch`、`+HEAD:`、`HEAD:refs/heads/loop/...` 拦截与跟进目录 `git log/diff/show` 放行）；
  2. **I5 写入权限**（macOS 符号链接/大小写校准、Windows NTFS junction/`\\?\` 长路径的角色推断与隔离）；
  3. **双向对账**（5.1/5.5 双向写入日志记录与核对）；
  4. **合并动作**（真实 GitHub/GitLab 合并接口原子透传确认的完整 `head` SHA 防漂移、禁自动合并与合入回读）；
  5. **复盘出仓脱敏**（5.11 自动词表 + `redact.yaml` 强制脱敏硬拦截与三去向分项勾选防越权）。
  - 独立检查器维护红线：独立检查器只能由未写过正式引擎代码的独立席位维护，严禁 import 正式引擎/CLI 代码。

## 验收

- 产物与构建方式：Python + `uv` 命令行工具包（macOS shell 与 Windows PowerShell `uv` 安装运行，不依赖系统自带 `python3`；无 UI/独立安装包产物）。
- 验收方式：命令行工具，**不建 verify skill**；采用 `run` 加黑盒步骤及 `impl-brief.md` 第 5 节全部门禁验收：
  1. **全量黑盒场景**：原原型仓全部 174 个场景及正式实现新增场景在正式代码上全部通过，保持黑盒接口，不允许为单个场景加豁免（先场景后代码）；
  2. **独立检查器**：每步核查 I1–I8 与「拿不准就停」，305+ 反例全通，独立席位维护、零 import 正式引擎；
  3. **有界状态穷举**：72+ 检查点 / 9,105 状态穷举零告警，全部可达 `loop:已结束`；
  4. **零个人配置**：Loop 根目录无个人配置、宿主无全局个人规则（如 `pstack-t3`）时全部场景与演练通过；
  5. **需求 7（5.11 深度复盘）3 类专项场景门禁**：① 四维指标精确计算且排除作废记录；② 三去向分项勾选确认与防越权；③ 出仓强制脱敏硬拦截；
  6. **双平台 CI 分层绿灯**（`windows-latest` + `macos-latest`）及非脚本化探索黑盒实操验证（遇假死、误导报错、越权或数据错归属直接判 FAIL）。
- 交给总镖头的试用方式：在零个人配置环境下通过 `uv` 运行本工具（如 `loop doctor`、`loop status --json`、`loop next` 及 #8 演练剧本），按每需求验收包给出的最简命令与核对点实操确认。

## 不做什么

- 不改第 3 章、3.4 决定清单、原有 4 张画板；第 5 章已定（`rev 1218`），确需改规格时先停下报总镖头，不私改。
- 不读、不改、不删、不提交仓库里 `docs/rethink/`、`docs/cleanroom/`、`docs/single-loop/`、`proto/single-loop/` 与 `.audit/` 下的历史架构讨论与审计文件（仅只读引用定稿快照 `.audit/design/ch5-r5-final.md` 与 `.audit/design/impl-brief.md`）。
- 不删 v2 旧代码（`scripts/`、`hooks/`、`tests/` 里现有 `.mjs`），直到演练通过并获总镖头批准。
- 不写任何特定宿主平台的调用对照表进协议文档（决定清单第 18 条）。
- 不做可视化 UI（HTML 或客户端），本次只交付 `loop status --json`（需求 2 / #5）。

## 额外停止条件

- **真机试手硬门禁**：需求 8（#11 演练准备与真机验收）交出验收包后必须硬停，等总镖头亲自上手试用确认放行后再拉起需求 9（#12），绝不以“无阻塞”或自行放行提前启动下游。
- **横向体检触发点**（按 `controller.md` 第 11 条派 1 位异厂只读审稿席，默认「镖师 `@xhigh`」，半小时只读体检并产出 1 页体检单与减法清单）：
  1. **里程碑横向体检 1**（完成需求 1–4 / #4–#7 后、启动需求 5 前）：重点核对无原型/正式平行死代码、模块与热点文件未发胖、双平台 CI 实跑绿灯。
  2. **里程碑横向体检 2**（完成需求 5–7 / #8–#10 后、启动需求 8 演练前）：跨已做需求串联一次端到端用户操作体检，清理冗余封装与体验割裂后再进演练。
- **项目专属停止条件**（遇到立刻停下报总镖头，不擅自执行）：
  - 要建远端仓库，包括私有演练仓库 `xxn-loop-drill`。
  - 要往飞书群发消息，包括 4 个演练测试群。
  - 要删文件（含删 v2 旧代码 `scripts/`、`hooks/`、`tests/` 中 `.mjs`）、强推、改别人的仓库。
  - 发现规格冲突，或需要改第 3 章 / 3.4 决定清单 / 原有 4 张画板 / 第 5 章（`rev 1218`）的不变式与面向用户规则。
  - 同一门禁连续两轮不过（按审查收敛协议算卡壳）或 R4 封顶仍未收敛。

## 续接

从需求 issue（#3–#12）的状态行与带 `<!-- lh:v1 ... -->` 标记的台账评论接着做。
