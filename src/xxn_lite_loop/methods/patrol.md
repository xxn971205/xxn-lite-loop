# 巡检方法论（全篇为 Loop 硬协议，不可覆盖）

## 1. 分层能力探测与快照质量护栏（严禁绑定单一宿主）

1. **有脚本跑脚本**，优先用本机只读脚本采集活跃会话。
2. **有数据源读数据源**，无脚本时读取环境提供的只读会话状态。
3. **有会话读会话**，用宿主只读查询生成快照。
   - 只提交核实的快照。用 `loop --host-sessions <快照文件> patrol`（全局选项放在子命令前）或 `XXN_LOOP_HOST_SESSIONS`。
   - 扫描首消息全文提取简报键，不能只看首行。范围不全或未经复核须在 `probe_meta` 标注 `incomplete=true` 或 `verified=false`，由脚本拒收。
   - 后台仍活跃时填 `background_active` 或 `active_background_tasks`。刚退出可填 `transient_grace_seconds` 与 `state_changed_at` 避免误判。
   - 中性快照 JSON 示例（`updated_at` 须带时区且未超 `max_age_seconds`，state 仅取 `"running"` 或 `"exited"`）：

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

4. **零数据源兜底**：无任何可用数据源时严禁伪造快照，直接运行 `loop patrol`，由脚本按台账超期阈值输出 `unverified_session_stale` 提醒，绝不记无持证 `失联`。

## 2. 周期节制与 0-token 预筛优先

- 外部定时器或无 Webhook 时的巡检会话先跑 `loop patrol --dry-run --prescreen --json`。预筛和正式巡检保持相同范围，`--repo` 与 `--group` 互斥。
  返回 `10` 静默待命，`0` 执行正式巡检，`1` 降级常规巡检。无快照配置时按台账和提醒预筛，已配但不可信返回 `1`。仅预筛更新 `<loop_home>/state/patrol-prescreen-state.json`。`--force` 强制唤醒。
- 提醒新增、变化或消退后复现时立即唤醒。管理会话换新后首次超阈值立即唤醒，占比或轮数上升不算换新。静默时清除消退键，保留上次唤醒时间和仅因正式巡检冷却静音的键。
- 重复唤醒至少间隔一个巡检周期。有发现、待记发现、疑似异常、待调度动作提醒或视图同步异常时至少隔 15 分钟。仅剩静态提醒或被动状态时至少隔 60 分钟。
- 可信快照确认目标需求范围内没有在跑或状态不明的调度时，待执行动作满该仓 `grace_seconds`（默认 120 秒）即首次补敲，`--ignore-grace` 免等待。后台任务仍算在跑。调度范围字段冲突或非法时，不能用剩余字段排除该调度。
  快照缺失、不可信或无法排除在跑调度时，首次补敲仍等 `bell_reminder_minutes`（默认 15 分钟）。同一动作重复补敲始终遵守此间隔。
- 若运行环境支持 0-token 定时触发或外部轻预筛（`XXN_LOOP_PATROL_PRESCREEN_CMD`：0 唤醒、10 静默跳过、其他 fail-safe 降级），优先用于唤醒前筛查，无变化不耗模型轮次。
- 无 0-token 预筛时按 `patrol.interval_minutes`（默认 15 分钟，范围 5–120 分钟）巡检，严禁高频自刷。交付/修复不等远端 PR CI，巡检只看失联、超期、偏离与对账。

## 3. 预检二次核实、静默降噪与退场底线

- 管理会话默认在上下文占用达到 70% 时提醒。执行单元默认关闭自动发现，按需设置 patrol.unit_context_pct（1 到 100），显式记录仍可换棒。
- `loop patrol --dry-run` 仅可写 HTTP 传输缓存。`loop patrol` 可复用已结束与待接管指纹并落盘发现。记失联前须预检，逐条复核会话与台账。
- 暂停时，快照早于简报或最近开停工记录则报 `paused_snapshot_stale`。可信且新鲜的快照中，退出或缺失的在途会话报 `paused_suspended`，按需求和简报静态冷却，不记失联。已有停机原因仍生效。恢复后等 `grace_seconds` 和适用的瞬态宽限期都过了，仍未运行才记失联。
- 复核真实异常（含待记发现、超期提醒、退场移交）或外部预筛持续故障需介入时，向搭档或调度单次汇总。排查中、无异常或仅等健康主干时静默，不循环空唤。
- `incomplete_repos` 非空不得退场。`allow_offline: true` 的仓离线仅列入 `offline_skipped_repos`，不阻止退场。显式目标离线仍报错。
- 仅当全仓扫描返回 `patrol_should_stop=true`（按单、仓或组过滤不得退场）且复查一次确认仍无活跃会话与待办时，移交剩余 `partner_handoff_user_waits` 并自行退场。
