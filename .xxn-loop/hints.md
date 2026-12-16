# xxn-lite-loop 仓内自举提示

- 本仓唯一工程规范见仓根 `AGENTS.md`，开工与验证前必读。
- 核心门禁命令：`uv run --locked python gate/run.py fast`（快检）、`local`（全场景）、`full`（含穷举，内核/账本/检查器终版 SHA 跑 1 次）。
- 在途需求或未释放认领存在时禁刷本机 `loop`；对齐自查跑 `uv run --locked python gate/self_host_upgrade.py status`。
- 仅在自然空窗期跑 `uv run --locked python gate/self_host_upgrade.py upgrade` 升级并记录 SHA 时间线。
- 本文件仅作提醒，若与 Loop 规范或仓根 `AGENTS.md` 冲突，一律让位于前两者。
