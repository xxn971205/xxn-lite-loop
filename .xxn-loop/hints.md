# xxn-lite-loop 仓内自举提示

- 本仓唯一工程规范见仓根 `AGENTS.md`，开工与验证前必读。文件测试夹具见 `gate/tests/fs_fixtures.py`。
- 日常跑定向测试与 `uv run --locked python gate/run.py fast`。按需排障再跑 `local` 或 `full`，CI 分层及场景预算见 `AGENTS.md` §3、§6。
- 涉及本仓的活跃需求、未停会话或未释放认领存在时禁刷本机 `loop`；对齐自查跑 `uv run --locked python gate/self_host_upgrade.py status`。
- 仅在自然空窗期跑 `uv run --locked python gate/self_host_upgrade.py upgrade` 升级并记录 SHA 时间线。
- 首次请求主干合并确认前按 `AGENTS.md` §3 跑 `gate/probes/pre_merge_combo_probe.py`。本提示让位于 Loop 规范与仓根 `AGENTS.md`。
