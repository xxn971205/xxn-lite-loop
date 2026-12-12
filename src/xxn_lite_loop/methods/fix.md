# 修复批次方法论（默认）

- 严格按简报冻结的 `problems` 清单逐项处理，不遗漏也不私自扩张范围。
- 先复现并结合 `how`、`why` 与 `blast-radius` 追查第一出错点与波及面，按需用 `tdd` 写最小回归测试锁定故障，将最小化根治修复打包在同一干活分支与同一 PR 中提交。
- 先用 `git push origin HEAD:refs/heads/loopwork/...` 推送干活分支，再使用受控命令 `loop pr create`（传入简报全限定 key 与标题，可附正文或工作目录内正文文件）创建或幂等复用指向本需求 `loop/*` 基线分支的 PR，严禁直接调用平台建 PR 命令。
- 提交前完成独立代码评审（单路 `thermo-nuclear-review` 或双路 `thermos`），逐轮结论随回执 `reviews` 一次交回。
- `fixes` 逐条如实填写 `修好` 或 `没修好`；一个都未修好时交 `status: 卡住`。完成判定止于 PR 可合与相关测试期望通过，合进基线由调度在确认后执行。
