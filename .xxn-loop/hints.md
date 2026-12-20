# xxn-lite-loop 仓内自举提示

- 本仓唯一工程规范见仓根 `AGENTS.md`，开工与验证前必读。
- 日常跑定向测试与 `uv run --locked python gate/run.py fast`。按需排障再跑 `local` 或 `full`，CI 分层及场景预算见 `AGENTS.md` §3、§6。
- 涉及本仓的活跃需求、未停会话或未释放认领存在时禁刷本机 `loop`；对齐自查跑 `uv run --locked python gate/self_host_upgrade.py status`。
- 仅在自然空窗期跑 `uv run --locked python gate/self_host_upgrade.py upgrade` 升级并记录 SHA 时间线。
- 本文件仅作提醒，若与 Loop 规范或仓根 `AGENTS.md` 冲突，一律让位于前两者。
