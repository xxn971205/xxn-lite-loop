# 阶段交付方法论（默认）

- 在独立 Git linked worktree 中先执行简报头部给出的 `loop claim` 认领命令（传入本简报全限定 key，从简报指定的远端需求基线提交起步，无需强制自建本地 `loopwork/*` 分支，兼容分离头指针或已有工作分支）；推送时统一使用 `git push origin HEAD:refs/heads/loopwork/...`，绝不直推默认分支或 `loop/*` 基线分支，不自行合并 PR。
- 推送后使用受控命令 `loop pr create`（传入本简报全限定 key 与标题，可附正文或工作目录内正文文件，详见 `loop pr create --help`）创建或幂等复用指向本需求 `loop/*` 基线分支的 PR，严禁直接调用平台建 PR 命令；正文自动附加 `Loop: <仓#号>` 并拦截平台自动关单关键词。
- 在交回前推完提交并建好 PR。Loop 按交回时自动读取平台 PR 填充回执中的 `delivery_pr` 字段（严禁在回执文件中手写 `delivery_pr` 或公共字段 by）；交回后补推或换 PR，需要新一轮交回。
- 按通用分流判据实施开发与独立评审：
  - **直行**：按需用 `tdd` 锁定关键路径，提交前做 `deslop` 与 `no-comments` 清理，交 1 位独立评审（`thermo-nuclear-review`）。
  - **定型（默认）**：先定清边界与契约再 `tdd` 落地，提交前做 `deslop` 与 `no-comments`，交 `thermos` 双独立评审并行（安全正确性 + 可维护性）。
  - **实证**：按可验证小单元逐步推进并真跑实证，提交前经 `thermos` 与 `interrogate` 严审。
- 无独立审稿写子命令：若沿用原分支与原 PR 接着改，先逐条响应既有审查意见再推新提交；逐轮评审结论须写入回执 `reviews` 列表（含 round/pass/blocking/summary），交回前先按简报交回段执行 `loop template receipt` 离线校验，再按简报第 7 段执行 `loop receipt`（可用 `--help` 查看回执必填字段）一次交回。
- 当路线不含阶段 `"4"`（如直行单干活单元）时，简报会自动附带测试期望（TE）全文；交付须让 `done_when` 逐条对应 TE 实测并附真实运行证据，严禁省窗口漏验。
