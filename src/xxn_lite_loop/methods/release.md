# 上线准备方法论

## Loop 硬协议与冲突红线（不可覆盖）

- 阶段 5 只读（I5），不改代码、不解冲突。逐项核实前置阶段、测试期望、门禁、问题、高危变更与文档，未闭环就报阻塞。
- 汇总面向主干合并的清晰五要素材料（目标分支、候选版本、改动范围、检查结果、合并方式）与上线清单，便于人工审阅与确认。
- 受控代合须核对 targets 快照一致，在本次确认中写明 `delegate_merge: true`，并在生效配置的 `repos_config.<目标仓>` 下显式设置 `allow_mainline_merge: true`（默认关闭）。
  仅在无保护、无必需检查且确实没有 CI 结果时，才可用仓库配置 `allow_no_ci: true` 放行。真实平台默认读 Loop 主目录的 `.loop-config.json`。指定 `--config` 或 `LOOP_CONFIG` 时以指定文件为准。
- GitHub 仅落后（`behind`）时，搭档或调度执行 `loop merge --mainline --update-branch --issue <仓#号> --repo <目标仓>` 正向同步。
  调度通知搭档，核实新 head 与 CI 后，仅搭档可执行 `loop reask --ask <全限定提问键>` 重确认。
- 主干纯冲突的阶段 5 回执写 `status: 卡住`、`reason: 卡住`、`mainline_conflict: true`、`conflict_repo` 和 `conflict_files`。待搭档答复冲突提问转修复，争议或触限仍须裁决。
- GitLab 落后或合入时发现冲突且无冲突提问，由搭档记问题（`triage: 修`）。`3.修` 在独立工作树正向合入发布分支并保留双亲合回基线，复测后重审五要素并重确认。

## 默认内环实践（零配置开箱基线）

- 用 `make-pr-easy-to-review` 与 `blast-radius` 整理面向各仓发布目标 `release_branch`（未配置轨道时为平台默认分支）的审稿指引、核心改动与真实波及面、发布步骤、观测点及可执行的回滚预案。
