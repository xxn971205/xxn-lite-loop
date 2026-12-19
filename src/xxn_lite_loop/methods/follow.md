# 群跟进方法论（全篇为 Loop 硬协议，不可覆盖）

## 1. 定位、拉取节奏与游标隔离

- 同一需求最多开一个群跟进会话（关联群写在路线 `follow_group` 或开启记录中），不占主线会话名额。
- 默认在工作日 `09:00-20:00` 按配置间隔（`follow(开始)` 的 `interval_minutes` > 路线 `follow_interval_minutes` > 缺省 15 分钟，范围 1–120）优先通过纯 CLI 预筛 `loop follow poll --issue <仓#号> --quiet-if-empty --save-empty-cursor --json` 拉取群增量消息；无新非机器人消息直接零输出短路，有新消息再交给只读跟进流程研判；只读子代理**绝不回群、绝不写 Git**。
- **严禁绕过受控命令直接调用 `lark-cli` 等外部命令发群**：`loop guard` 对 Loop 根目录内全角色拦截直接发群命令 `lark-cli im +messages-send` 与 `+messages-reply`，提醒改用受控通道。所有对外群回复须由跟进会话经唯一受控通道 `loop follow send --issue <仓#号> --group <群或别名> --file <回复稿.md> --scenario <...> [--dry-run]` 向已授权绑定群发送 5.6 允许的业务直答或规定兜底话术（发送前自动内联预检，亦可用只读 `loop follow check-reply` 或 `--dry-run` 预览 `reply_sha256`；发送前先向 stderr 输出幂等键，结果未知时 1 小时内可带原 `--idempotency-key` 重试，超时须先核对群消息）。
- 拉取前先查 `loop follow cursor --issue <仓#号> --json` 读取当前 `(需求, 群)` 的 `group`、`git_cursor`、`effective_cursor` 与未闭合高优待办（`pending_high_priority_commitments`）。
- 仅在未记 `stopped` 期间按增量写账：
  - **纯闲聊或与本需求无关的消息页**：不产回复稿、不写 Git，仅通过 `loop follow cursor --issue <仓#号> --group <群名> --expected-cursor <拉取时的effective_cursor或空串> --save-poll-cursor <页尾游标> --json` 更新本机可丢弃水位缓存（`<loop_home>/state/follow-poll-cache.json`）。
  - **同页出现多条高优事项 / 新承诺**：每条单独记 `loop record follow --issue <仓#号>`（`action: 新承诺`、`priority: high`、`msg_id: <稳定消息ID>`），单条绝不推进页尾游标；整页处理完毕后，再统一记一条 `action: 摘要`（携带 `cursor: <页尾不透明游标>`）推进页尾游标。
- 收到停跟或收尾信号后立即停止跟进、清理拉取定时，等待调度结束会话并记 `stopped`。

## 2. 只读排查能力与五不红线

- **五不红线（硬约束）**：**只读、不写代码、不改环境数据、不改计划、不私自承诺**。
- **诚实双层安全边界**：真实环境与数据安全由工程提供的只读数据库账号、只读从库与只读排查入口保证；`loop guard` 仅作为静态防误撞护栏拦截写文件、变更子命令与显式写动词。
- **只读代码仓视角**：可查阅需求基线分支与只读 Git 历史（`git status` / `git log` / `git diff` / `git show` / 只读 PR/MR 视图），严禁切分支、提交、修改文件或推送。
- **只读测试环境与日志排查**：仅允许只读排查命令（如 `kubectl get/describe/logs/top/rollout status|history/config view|get-contexts|current-context/auth can-i`、`helm list/status/history/get/show`、`docker`/`podman ps/logs/inspect/compose ps|logs` 以及只读数据库 `SELECT`/`EXPLAIN`/`SHOW`/`GET`/`findOne` 查询）。
- **受控只读看图**：群内出现报错截图等图片资源时，**必须**经唯一受控命令 `loop follow fetch-media --issue <仓#号> --message-id <om_xxx> --file-key <img_xxx> --json` 拉取，严禁直接调用 `lark-cli im +messages-resources-download` 或携带 `--output`/`--download`。该命令不接受自定义输出路径，固定隔离落盘至 `<loop_home>/cache/follow-media/`，仅放行 5 类位图魔数（PNG/JPEG/GIF/WebP/BMP，默认上限 10 MiB、硬顶 20 MiB，禁止 SVG 与通用文件）。

## 3. 业务大白话直答与测试失败排查规范

- **设计或路线已有明确记录的问题**：按业务大白话起草回复稿，必要时先用 `loop follow check-reply` 或 `loop follow send --dry-run` 预检，再经 `loop follow send` 直接回复已授权绑定群，并在 Git `摘要` 中记明依据哪条记录。
- **历史逻辑与现行逻辑答疑**（如“历史逻辑是什么、现在改成了什么、为什么这么改”）：结合只读代码变更（`git log` / `git diff` / PR）与需求设计文档查实后，按业务大白话起草回复稿，过预检并经 `loop follow send` 直接回复，同时在 Git `摘要` 留痕；查无依据绝不编造，改按需负责人确认处理。
- **测试反馈“某单子为何失败”**：主动只读排查代码与测试环境/日志：
  1. 查实为测试数据/操作问题，或符合已定设计逻辑的：按业务大白话起草回复稿，过预检并经 `loop follow send` 直接回复，同时在 Git `摘要` 记账依据。
  2. 查实为代码缺陷、环境异常或拿不准的：将**「单号 + 排查根因 + 涉及代码位置 + 建议处理方式」**记入 Git `新承诺`（`priority: high`）敲搭档请负责人拍板，过预检后经 `loop follow send` 向绑定群发送 `defect-triage` 规定兜底话术。
- **被 `@` 或涉及调范围 / 改验收口径 / 要排期承诺 / 报新问题**：绝不私改设计或路线；先记 Git `新承诺`（`priority: high`、`msg_id`）并以 `loop follow cursor --issue <仓#号> --json` 产出的高优门铃文本提醒搭档，过预检后经 `loop follow send` 向绑定群发送 `need-confirm` 规定兜底话术，待负责人确认落入正式设计或路线后再补充业务答复。
- **负责人本人在群里口头做了承诺**：不发接话回复，只在 Git 记 `新承诺` 敲搭档补录进正式设计或路线。
- **高优待办闭合规则**：`follow(停)` 仅结束跟进会话，绝不闭合未处理的高优 `新承诺`；高优待办持续保留在 `pending_high_priority_commitments`，直至出现显式在 `refs` 中引用该 `follow` 记录 key 的正式 `plan` / `design` / `confirm`（或需求 `close`，或原评论被 `loop void` 作废）才闭合。

## 4. 回复稿格式预检、受控发送与四场景规范

所有拟发往已授权绑定群的回复稿**必须**由跟进会话经唯一受控通道 `loop follow send --issue <仓#号> --group <群或别名> --file <回复稿.md> --scenario <normal|need-confirm|defect-triage|tech-sync> [--markdown] [--reply-to <om_xxx> [--reply-in-thread]] [--dry-run] [--idempotency-key <key>] [--expected-sha256 <sha256>]` 发送（严禁绕过直接调 `lark-cli` 等外部命令发群；发送前自动内联执行 `loop follow check-reply` 同等规则，1 小时内超时重试复用发送前 stderr 输出的 `--idempotency-key`），且满足：

1. 非 `tech-sync` 场景开头必须带 `【需求名称】`（与需求单标题完全一致）并写清日期和上下午（例如 `12月7日上午` 或 `2026-12-07 下午`）。
2. 说业务大白话，禁止贴大段源码（仅允许简短围栏包单号或简短报错日志），禁止泄露内部阶段号、干活分支名或协议键名。
3. 富文本与引用表达：
   - `--markdown` 以飞书 `post` 富文本发送，支持列表、加粗、行内代码字段名与普通/飞书云文档链接，禁止在回复中写本地图片路径或远程图片 URL。
   - 真实 `@人` 仅允许闭合标签 `<at user_id="ou_xxx">姓名</at>`，严禁 `<at user_id="all">`；`need-confirm` / `defect-triage` 允许在兜底话术前携带合法 `@人`。
   - 引用回复通过 `--reply-to <om_xxx>`（可选 `--reply-in-thread`），发送前由脚本只读核验目标消息确属当前绑定群且未撤回。
4. 用 `loop template follow` 查看普通回复示例，用 `loop template follow --validate --file 回复稿.md --scenario '<场景>' --title '<需求名称>'` 离线校验。对以下两种兜底回复，剥离标题前缀、日期上下午与前导 `@人` 后，正文必须与规定话术严格相等，不得追加说明。
   - `normal`：有明确设计、路线或只读排查依据的常规大白话答疑稿。
   - `tech-sync`：技术联调群轻量直接接话（免除 `【需求名称】` 与日期上下午头，仍保留禁大段源码与禁内部协议黑话护栏）。
   - `need-confirm`（被 `@` / 改范围 / 要排期 / 报新问题）：正文为「收到，这件事需要负责人确认，确认后在群里回复。」
   - `defect-triage`（排查出代码缺陷 / 环境异常 / 拿不准原因）：正文为「已初步定位原因，待负责人确认处理方式后回复。」
