# 巡检方法论（全篇为 Loop 硬协议，不可覆盖）

## 1. 分层能力探测与快照质量护栏（严禁绑定单一宿主）

1. **有脚本跑脚本**：优先运行本机已配置的只读探测脚本，汇总当前活跃会话为标准快照。
2. **有数据源读数据源**：无现成脚本时，读取运行环境提供的只读会话状态数据源生成标准快照。
3. **有会话读会话**：借助当前宿主只读会话查询能力整理真实在跑会话，生成标准快照。
   - 以上三层统一把真实快照喂给 `loop --host-sessions <快照文件> patrol`（全局选项 `--host-sessions` 须写在子命令之前，也可用 `XXN_LOOP_HOST_SESSIONS`）；绝不编造或猜测未核实的会话状态。
   - 采集简报键须扫描多行首消息全文（严禁只扫首行截断）；若快照扫描范围不完整或未复核，必须标注 `probe_meta`（`incomplete=true` 或 `verified=false`）交脚本 fail-closed 拒收，绝不充当可信快照。
   - 若会话前台暂歇但仍有活跃后台任务，如实填写 `background_active` 或 `active_background_tasks`；刚切换退出的会话可提供 `transient_grace_seconds` 与 `state_changed_at` 避免瞬态误判。
   - 中性快照 JSON 示例（`updated_at` 须带时区且未超 `max_age_seconds`，state 仅取 `"running"` 或 `"exited"`）：`{"v":1,"trusted":true,"updated_at":"2026-12-01T10:15:00+08:00","max_age_seconds":300,"sessions":{"owner/repo#1:brief:3.1#1":{"state":"running","last_activity_at":"2026-12-01T10:15:00+08:00"}}}`。
4. **零数据源兜底**：无任何可用数据源时严禁伪造快照，直接运行 `loop patrol`，由脚本按台账超期阈值输出 `unverified_session_stale` 提醒，绝不记无持证 `失联`。

## 2. 周期节制与 0-token 预筛优先

- 外部定时器可运行 `loop patrol --dry-run --prescreen --json`。无 Webhook 时，巡检会话每轮先运行同一命令。返回 `10` 静默待命，`0` 唤醒执行正式 `loop patrol`，`1` 降级执行常规巡检。未配置宿主快照时按台账和提醒预筛，已配置的快照不可信时返回 `1`。仅预筛更新 `<loop_home>/state/patrol-prescreen-state.json`。`--force` 强制唤醒。
- 新增、变化或消退后复现的提醒立即唤醒。管理会话换新后首次超阈值立即唤醒，同一会话的占比或轮数上升不算换新。静默时清除已消退的键，保留上次唤醒时间。
- 重复唤醒至少间隔一个巡检周期。仍有发现、待记发现、疑似异常、待调度动作提醒或视图同步异常时，最短间隔为 15 分钟。仅剩静态提醒或被动状态时，最短间隔为 60 分钟。
- 可信快照确认目标需求范围内没有在跑或状态不明的调度时，待执行动作满该仓 `grace_seconds`（默认 120 秒）即首次补敲，`--ignore-grace` 免等待。后台任务仍算在跑。快照缺失、不可信或无法排除在跑调度时，首次补敲仍等 `bell_reminder_minutes`（默认 15 分钟）。同一动作重复补敲始终遵守此间隔。
- 若运行环境支持 0-token 定时触发或外部轻预筛（`XXN_LOOP_PATROL_PRESCREEN_CMD`：0 唤醒、10 静默跳过、其他 fail-safe 降级），优先用于唤醒前筛查，无变化不耗模型轮次。
- 无 0-token 预筛时，严格按 `patrol.interval_minutes`（默认 15 分钟，合法范围 5–120 分钟）周期运行，严禁短间隔高频自刷；代码交付/修复会话不等远端 PR CI 即异步交回，巡检只关注失联、超期、偏离与对账。

## 3. 预检二次核实、静默降噪与退场底线

- 管理会话默认在上下文占用达到 70% 时提醒。执行单元默认关闭自动发现，按需设置 patrol.unit_context_pct（1 到 100），显式记录仍可换棒。
- 明确区分只读预演 `loop patrol --dry-run`（仅可写 HTTP 传输缓存，不写业务状态与台账）与正式执行 `loop patrol`（可复用已结束与待接管指纹缓存并落盘发现）；发现待落账 `失联` 须先预检再逐条二次核实真实会话与台账，确认后再落账。
- 仅在二次核实确认真实异常（含待落账发现、超期等待处理提醒或退场移交 `partner_handoff_user_waits`），或外部预筛持续故障需介入时，向搭档或调度单次汇总回报。排查、预检复核、无异常周期及仅剩健康主干等待态均保持静默，不分条刷屏，不循环空唤。
- 仅当全仓扫描返回 `patrol_should_stop=true`（单需求过滤不得退场）且复查一次确认仍无活跃会话与待办时，移交剩余 `partner_handoff_user_waits` 并自行退场。
