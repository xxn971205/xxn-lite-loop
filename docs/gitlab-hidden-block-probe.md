# GitLab 隐藏数据块（`<!-- loop:v1 ... -->`）往返探针与核查留档

## 1. 背景与目的

`xxn-lite-loop` 使用隐藏 HTML 注释块 `<!-- loop:v1 ... -->` 在 Issue 评论中携带结构化 JSON 状态载荷。本文档记录本机 GitLab CLI（`glab`）可用性核查结论、验证边界，以及配套只读默认探针脚本 [gitlab_hidden_block_probe.py](../gate/probes/gitlab_hidden_block_probe.py) 的用法与后续实测核对清单。

## 2. 本机只读核查事实（2026-12-06）

以下结论均通过本地只读命令复核，未向任何远端仓库写入数据：

- **`glab` 版本与路径**：`glab 1.116.0 (e8436ca8a)`，位于 `/opt/homebrew/bin/glab`。
- **配置文件**：`~/Library/Application Support/glab-cli/config.yml` 中配置了 4 个 host：
  - `gitlab.com`：`user` 字段为空；执行只读探针 `glab auth status --hostname gitlab.com` 返回 `401 Unauthorized`（`GET https://gitlab.com/api/v4/user: 401 {message: 401 Unauthorized}`）。
  - `gitlab.dmall.com`、`gitlab.dmall-os.cn`、`gitlab.rta-os.com`：均为公司内网 GitLab 实例，当前网络超时不可达，且属于公司仓库而非个人可控测试目标。
- **环境变量**：未设置 `GITLAB_TOKEN` 与 `GLAB_TOKEN`。

## 3. 结论与验证边界

- **现状**：本机当前无已授权、可达且属于个人可控的 GitLab 测试仓库 / Issue。
- **红线遵守**：严格未新建任何远端仓库，也未向任何第三方或公司 GitLab 仓库发送评论或写入数据。
- **未验证项**：真实 GitLab 实例对 `<!-- loop:v1 ... -->` 隐藏注释评论的 API 写入与回读往返行为尚未实测。该项已标记为未验证项上报长程主控，留待需求 #3 / Issue #6 实证级 Phase 0 在获授权的个人可控 GitLab 目标上补测完成。

## 4. 探针脚本用法

### 4.1 默认只读认证检查

```bash
uv run --locked python gate/probes/gitlab_hidden_block_probe.py --check-auth --host gitlab.com
```

- 不带 `--write-probe` 时默认处于只读 `--check-auth` 模式，仅执行 `glab --version` 与 `glab auth status --hostname <host>`。
- 带子进程超时保护（默认 15s，可用 `--timeout` 调整），并自动脱敏输出中的 token、授权头与 URL 凭据。

### 4.2 授权后的真实写入/回读往返实测

在获得已授权且个人可控的 GitLab 测试仓库与测试 Issue 后，**必须同时显式传入** `--host`、`--project`、`--issue` 与 `--allow-write-probe`（缺任一参数直接拒绝执行并返回非 0，绝不自动建仓或猜测目标）：

```bash
uv run --locked python gate/probes/gitlab_hidden_block_probe.py \
  --write-probe \
  --allow-write-probe \
  --host <host> \
  --project <owner/repo> \
  --issue <iid>
```

脚本通过 `glab api` 发表一条包含多行正文、中文 UTF-8、嵌套 JSON 与特殊转义字符的测试评论，随后回读该 note 原文并逐字段比对，输出包含 `html_comment_preserved`、`html_comment_escaped`、`html_comment_stripped`、`payload_roundtrip_match`、`chinese_preserved`、`newlines_preserved` 与 `field_diffs` 的结构化 JSON 结论。

### 4.3 离线单元测试

```bash
uv run --locked python -m unittest gate/tests/test_gitlab_probe.py -v
```

## 5. 需求 #3 Phase 0 实测核对清单

在个人可控 GitLab 测试目标上执行 `--write-probe` 后，按以下清单逐项核对并留档：

- [ ] **HTML 注释原样保留**：`comparison.html_comment_preserved` 为 `true`，`html_comment_escaped` 与 `html_comment_stripped` 均为 `false`。
- [ ] **中文 UTF-8 与 JSON 引号无转义损坏**：`comparison.payload_roundtrip_match` 与 `comparison.chinese_preserved` 为 `true`，`comparison.field_diffs` 为空数组，双引号、反斜杠、`<>&` 与 `-->` 编码未损坏。
- [ ] **换行与多行正文保持**：`comparison.newlines_preserved` 为 `true`，多行可见正文与字符串内 `\n` 未折叠或丢失。
- [ ] **note ID 稳定可回读**：创建返回有效整数 `note_id`，通过 `projects/<encoded>/issues/<iid>/notes/<note_id>` GET 回读成功且 `body` 一致。
- [ ] **Web UI 渲染隐藏不外显**：在对应 GitLab Issue 网页端刷新查看该条评论，确认可见正文正常渲染，`<!-- loop:v1 ... -->` 隐藏块在页面中不可见且未泄露 JSON 原文。
- [ ] **清理与留痕方式**：记录实测时间、GitLab 实例版本（如自建/SaaS）、脱敏后的 `note_id` 与探针 JSON 结果；测试完成后按需删除测试评论或保留在个人沙箱 Issue 中作为回归留痕。
