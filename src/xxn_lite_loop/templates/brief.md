# Loop 简报模板（5.3 参考）

1. 头：{会话标题} | 需求：{主仓#号} | 简报：{主仓#号}:brief:{单元}#{次数} | 仓库：{参与仓列表} | 认领：`loop claim --brief {主仓#号}:brief:{单元}#{次数}` | 推送目标：`git push origin HEAD:refs/heads/{干活分支（仅交付/修复）}` | 身份：{阶段/修复/裁决/跟进/复盘}会话 | 第 {次数} 次 | 档位：{直行/定型/实证}
2. 任务：{本单元任务说明；修复批次附冻结待修问题清单；重开附上次卡点、答复或失败原因}
3. 完成判定：
  - C1: {可客观验证的完成判定（路线不含阶段 4 时，交付/修复单元的 `done_when` 须逐条对应测试期望 TE）}
  - （阶段 4 及不含阶段 4 的交付/修复路线原样抄入设计文档中的 `## 测试期望` 全文）
4. 依据：设计版本 v{版本} (hash={全文摘要}, design_hash={主体摘要}, te_hash={测试期望摘要})；关联记录 refs={关联记录键列表}
5. 做法与方法论（固定 6 行路径中立指引，不将方法论与 `hints.md` 正文内联进共享简报）：
  - 档位与四层规则优先级：Loop 规范 > 工程规范 > 个人方法论 > Loop 默认方法论。
  - 覆盖与冲突让位：本机 `<loop_home>/methods/` 同名整份替换默认版；全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准。
  - 按需本机读取：`loop help --method common`、`loop help --method <阶段名>`；`hints.md` 仅作提醒，按需在本机读取 `.xxn-loop/hints.md` 或 `<loop_home>/hints.md`。
6. 边界（引擎按角色固定渲染硬契约，个人覆盖方法论不破坏状态机）：平台写操作只走 loop 脚本；非代码单元不出现干活分支/PR 条款，单仓不出现 `--join`；交付/修复须在独立 worktree 推 `git push origin HEAD:refs/heads/loopwork/...`、用 `loop pr create` 建/复用 PR、完成本地快检与非作者独立实证即交回（不等远端 PR CI，由调度合基线守 CI 门禁），严禁手写 `delivery_pr`/`by` 并注入当前路线 `review_limit` 精确规则；跟进单元附精简五不红线与受控发群契约；工作会话全周期只允许提交一次 `loop receipt`（裁决只允许一次 `loop ruling`），子代理不写 Git、不对外说话。
7. 交回：先离线校验，再执行一次交回命令——worktree 代码单元直接运行 `loop receipt --brief <全限定简报键> --file 回执.md`（认领后自动绑定，亦可显式传 `--claim '<认领ID>'`）；非代码轻量认领单元须带 POSIX shell 安全单引号占位 `loop receipt --brief <全限定简报键> --claim '<认领ID>' --file 回执.md`（或裁决 `loop ruling --brief <全限定简报键> --claim '<认领ID>' --file 裁决.md`），随后发单行结构化门铃通知即停手等待调度结束会话（禁止继续写入或轮询）。中途发生上下文压缩须先重读本简报和本阶段记录。
