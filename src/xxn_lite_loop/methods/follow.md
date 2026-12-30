# 群跟进方法论（全篇为 Loop 硬协议，不可覆盖）

## 1. 定位、拉取节奏与游标隔离
- 同一需求最多开一个群跟进会话（关联群写在路线 `follow_group` 或开启记录中），不占主线会话名额。
- 工作日 `09:00-20:00` 优先用纯 CLI 预筛。间隔 1–120 分钟，依次取 `follow(开始)` 的 `interval_minutes`、路线 `follow_interval_minutes`、默认 15 分钟。
  `loop follow poll --issue <仓#号> --quiet-if-empty --save-empty-cursor --json` 增量拉取，过滤机器人与代理，无新消息零输出，否则只读研判。
  只读子代理**绝不回群、绝不写 Git**。
- 严禁绕过受控命令直接调用 `lark-cli` 等外部命令发群。`loop guard` 在 Loop 根目录内对全角色拦截 `lark-cli im +messages-send` 与 `+messages-reply`，提示受控通道。仅跟进会话可用
  `loop follow send --issue <仓#号> --group <群或别名> --file <回复稿.md> --scenario <...> [--dry-run]` 向已授权绑定群发送 5.6 允许的业务直答或规定兜底话术。
  用只读 `loop follow check-reply` 或 `--dry-run` 预览 `reply_sha256`，发送与重试见第 4 节。
- 拉取前查 `loop follow cursor --issue <仓#号> --json` 读 `(需求, 群)` 的 `group`、`git_cursor`、`effective_cursor` 与未闭合高优待办（`pending_high_priority_commitments`）。
- 仅在未记 `stopped` 期间增量写账：
  - **纯闲聊或无关页**：不产回复稿、不写 Git，
    仅通过 `loop follow cursor --issue <仓#号> --group <群名> --expected-cursor <拉取时的effective_cursor或空串> --save-poll-cursor <页尾游标> --json`
    更新本机可丢弃水位缓存（`<loop_home>/state/follow-poll-cache.json`）。
  - **同页多条高优事项 / 新承诺**：每条单独记 `loop record follow --issue <仓#号>`（`action: 新承诺`、`priority: high`、`msg_id: <稳定消息ID>`），单条绝不推进页尾游标；
    整页处理完再记一条 `action: 摘要`（携带 `cursor: <页尾不透明游标>`）推进页尾游标。
- 收到停跟或收尾信号后立即停止跟进、清理拉取定时，等待调度结束会话并记 `stopped`。

## 2. 只读排查能力与五不红线
- **五不红线（硬约束）**：**只读、不写代码、不改环境数据、不改计划、不私自承诺**。
- **诚实双层安全边界**：环境与数据安全靠工程的只读数据库账号、只读从库与只读排查入口；`loop guard` 仅静态拦截写文件、变更子命令与显式写动词。
- **只读代码仓视角**：可查阅需求基线分支与只读 Git 历史（`git status` / `git log` / `git diff` / `git show` / 只读 PR/MR 视图），严禁切分支、提交、修改文件或推送。
- **只读测试环境与日志排查**：仅允许只读排查命令（如 `kubectl get/describe/logs/top/rollout status|history/config view|get-contexts|current-context/auth can-i`、
  `helm list/status/history/get/show`、`docker`/`podman ps/logs/inspect/compose ps|logs` 以及只读数据库 `SELECT`/`EXPLAIN`/`SHOW`/`GET`/`findOne` 查询）。
- **受控只读看图**：群内图片只能经 `loop follow fetch-media --issue <仓#号> --message-id <om_xxx> --file-key <img_xxx> --json` 拉取，
  严禁直接调用 `lark-cli im +messages-resources-download` 或携带 `--output`/`--download`。

## 3. 业务大白话直答与测试失败排查规范

- 下列直答均用业务大白话，经预检后用 `loop follow send` 回复已授权绑定群，并在 Git `摘要` 记明依据。
- 设计或路线已明确的问题按记录直答。历史逻辑与现行逻辑（原行为、变化及原因）结合只读代码变更（`git log` / `git diff` / PR）与需求设计文档查实，查无依据绝不编造，转负责人确认。
- **测试反馈“某单子为何失败”**：主动只读排查代码与测试环境/日志：
  1. 测试数据/操作问题或符合已定设计逻辑，查实后直答。
  2. 查实为代码缺陷、环境异常或拿不准的：将「单号 + 排查根因 + 涉及代码位置 + 建议处理方式」记入 Git `新承诺`（`priority: high`）敲搭档请负责人拍板，按第 1 节发 `defect-triage` 规定兜底话术。
- **被 `@` 或涉及调范围 / 改验收口径 / 要排期承诺 / 报新问题**：绝不私改设计或路线；
  先记 Git `新承诺`（`priority: high`、`msg_id`）并以 `loop follow cursor --issue <仓#号> --json` 产出的高优门铃文本提醒搭档，按第 1 节发 `need-confirm` 规定兜底话术，
  负责人确认并写入正式设计或路线后再答复。
- 负责人在群内口头承诺时不接话，只记 Git `新承诺` 敲搭档补录进正式设计或路线。
- **高优待办闭合规则**：`follow(停)` 仅结束跟进会话，绝不闭合未处理的高优 `新承诺`；
  保留在 `pending_high_priority_commitments`，直至有显式在 `refs` 中引用该 `follow` 记录 key 的正式 `plan` / `design` / `confirm`（或需求 `close`，或原评论被 `loop void` 作废）才闭合。

## 4. 回复稿格式预检、受控发送与四场景规范

`loop follow send` 按 `--scenario` 自动内联执行 `loop follow check-reply` 同等预检。可用 `--expected-sha256 <sha256>` 校验预览稿。
结果未知时，1 小时内可复用发送前 stderr 输出的 `--idempotency-key` 重试，超时先核对群消息。

1. 非 `tech-sync` 场景开头必须带 `【需求名称】`（与需求单标题完全一致）并写清日期和上下午（例如 `12月7日上午` 或 `2026-12-07 下午`）。
2. 说业务大白话，禁止贴大段源码（仅允许简短围栏包单号或简短报错日志），禁止泄露内部阶段号、干活分支名或协议键名。
3. 富文本与引用表达：
   - `--markdown` 以飞书 `post` 富文本发送，支持列表、加粗、行内代码字段名与普通/飞书云文档链接，禁止在回复中写本地图片路径或远程图片 URL。
   - 真实 `@人` 仅允许闭合标签 `<at user_id="ou_xxx">姓名</at>`，严禁 `<at user_id="all">`；`need-confirm` / `defect-triage` 允许在兜底话术前携带合法 `@人`。
   - 引用回复通过 `--reply-to <om_xxx>`（可选 `--reply-in-thread`），发送前由脚本只读核验目标消息确属当前绑定群且未撤回。
4. 用 `loop template follow` 查看普通回复示例，用 `loop template follow --validate --file 回复稿.md --scenario '<场景>' --title '<需求名称>'` 离线校验。
   对以下两种兜底回复，剥离标题前缀、日期上下午与前导 `@人` 后，正文必须与规定话术严格相等，不得追加说明。
   - `normal`：有明确设计、路线或只读排查依据的常规大白话答疑稿。
   - `tech-sync`：技术联调群直接接话（免 `【需求名称】` 与日期上下午头，仍保留禁大段源码与禁内部协议黑话护栏）。
   - `need-confirm`（被 `@` / 改范围 / 要排期 / 报新问题）：正文为「收到，这件事需要负责人确认，确认后在群里回复。」
   - `defect-triage`（排查出代码缺陷 / 环境异常 / 拿不准原因）：正文为「已初步定位原因，待负责人确认处理方式后回复。」
