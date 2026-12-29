# 巡检方法论（全篇为 Loop 硬协议，不可覆盖）

## 1. 分层能力探测与快照质量护栏（严禁绑定单一宿主）

1. **有脚本跑脚本**：优先用本机只读脚本采集活跃会话。
2. **有数据源读数据源**：无脚本时读取环境只读会话状态。
3. **有会话读会话**：用宿主只读查询生成快照，通过 `loop --host-sessions <快照文件> patrol`（全局选项置前）或 `XXN_LOOP_HOST_SESSIONS` 传入；仅提交核实快照。
   扫描首消息全文提取简报键；范围不全或未经复核须在 `probe_meta` 标注 `incomplete=true` 或 `verified=false`，由脚本拒收。
   后台仍活跃时填 `background_active` 或 `active_background_tasks`；刚退出可填 `transient_grace_seconds` 与 `state_changed_at`。
   中性快照 JSON 示例（`updated_at` 须带时区且未超 `max_age_seconds`，state 仅 `"running"` 或 `"exited"`）：

   ```json
   {"v":1,"trusted":true,"updated_at":"2026-12-01T10:15:00+08:00","max_age_seconds":300,"sessions":{"owner/repo#1:brief:3.1#1":{"state":"running","last_activity_at":"2026-12-01T10:15:00+08:00"}}}
   ```

4. **零数据源兜底**：严禁伪造快照，直接运行 `loop patrol`，按台账超期阈值报 `unverified_session_stale`，绝不记无持证 `失联`。

## 2. 周期节制与 0-token 预筛优先

- 批量巡检查全部开放单、10 分钟回看增量结单和本机未结事项。历史单仅改标签可能漏检，用 `loop patrol --issue <仓#号>` 强审。
- 外部定时器或无 Webhook 的巡检先跑 `loop patrol --dry-run --prescreen --json`（与正式巡检同范围，`--repo` 与 `--group` 互斥）。
  返回 `10` 静默待命，`0` 正式巡检，`1` 降级常规；无快照按台账与提醒预筛，已配不可信返 `1`。仅预筛写 `<loop_home>/state/patrol-prescreen-state.json`，`--force` 强唤。
- 提醒新增、变化、消退复现或管理会话换新首次超阈值立即唤醒（占比或轮数上升不算换新）；静默清消退键，保留上次唤醒与冷却键。
- 重复唤醒至少隔一个周期：有发现、疑似异常、待调度提醒或视图异常 ≥15 分钟；仅静态提醒或被动态 ≥60 分钟。
- 可信快照确认目标范围内无在跑或不明调度时，待执行动作满 `grace_seconds`（默认 120s）即首次补敲，`--ignore-grace` 免等；后台任务算在跑，范围字段冲突不得排除。
  快照缺失、不可信或无法排除在跑调度时，首次补敲仍等 `bell_reminder_minutes`（默认 15m）；重复补敲始终遵守此间隔。
- 若环境支持 0-token 轻预筛（`XXN_LOOP_PATROL_PRESCREEN_CMD`：0 唤醒、10 跳过、其他降级）优先使用；否则按 `patrol.interval_minutes`（默认 15m，5–120m）巡检，禁高频自刷。交付/修复不等 PR CI。

## 3. 预检复核、退场与冻结旧窗自停硬协议

- 管理会话上下文默认 70% 提醒；执行单元默认关闭自动发现，按需设 patrol.unit_context_pct（1–100），显式记录仍可换棒。
- `loop patrol --dry-run` 仅写 HTTP 缓存；`loop patrol` 复用已结束与待接管指纹并落盘发现。记失联前须预检复核会话与台账。
- 暂停时快照早于简报或最近开停工报 `paused_snapshot_stale`；可信新鲜快照中退出或缺失在途会话报 `paused_suspended`（静态冷却，不记失联，旧停机原因仍生效）。
  恢复后过 `grace_seconds` 和瞬态宽限期仍未运行才记失联。
- 复核真实异常（含待记发现、超期提醒、退场移交）或外部预筛持续故障需介入时向搭档或调度单次汇总；排查中、无异常或仅等健康主干时静默。
- `incomplete_repos` 非空不得退场；`allow_offline: true` 的仓离线仅列 `offline_skipped_repos`，不阻止退场；显式目标离线仍报错。
  按 `--issue` 单单过滤不得退场，且过滤结果不得用于**全仓**退场或影响其他组。
- **全仓巡检**：全仓扫描返回 `patrol_should_stop=true` 且复查一次仍无活跃会话与待办时，移交剩余 `partner_handoff_user_waits`、卸载全局预筛并停用自身定时唤醒后退场。
- **专职分仓/分组巡检（`--group <组>` / `--repo <仓>`）**：同范围扫描返回 `patrol_should_stop=true` 且复查一次仍无本范围活跃会话、待办与 `incomplete_repos` 时，
  向对应搭档移交剩余 `partner_handoff_user_waits`（或汇报本范围空闲），**仅卸载属于本范围的预筛并停用/删除绑定在自身窗口的定时唤醒后自行退场**（严禁触动全局或其他组的定时器）。
- **换窗与冻结旧窗自停**：巡检换窗交接或退场前，必须先卸载旧窗预筛并停用/删除绑定在旧窗的定时唤醒；新巡检窗须新建绑定自身的定时唤醒，严禁复用旧窗定时唤醒或 Webhook。
  已冻结交接或已退场的旧巡检窗若再被残留定时唤醒，**必须当场主动停用/删除自身定时唤醒并确认卸载对应预筛彻底下线**，严禁仅口头回复“已冻结不执行”后继续空转。
