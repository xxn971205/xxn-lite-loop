# 工作台 2.0 候选复核

在同一个干净提交上按 [README](README.md) 安装锁定依赖、构建和测试。全程用隔离账号和临时工程。候选只供本地试装，未签名分发、未公证、未发布。不要替换日用引擎或修改在途需求。

## 核对单一候选

本轮 CLI 为 4.5.0，工作台单独标为 2.0.0。按提交和包摘要核对候选。在仓根将 `git archive 67f4ec68 src` 的输出解到空临时目录，令 `PREVIOUS_CLI_SRC` 指向解出的 `src` 绝对路径。桌面升级或回退按下方步骤操作。若还需回退引擎，先暂停相关需求，在副本上验证旧版读取能力。旧版不能核算时只查历史，恢复兼容版本并核对清单后再推进。

在仓根记录 `git rev-parse HEAD`、`git status --short`、系统版本、架构和 `uv run --locked loop --version`。以下命令在 `desktop/` 执行。Mac 使用 arm64，Windows 使用 x64。两端都核对 Electron 45.0.0 压缩包内置摘要。签名时间、文件时间和压缩工具可能影响包摘要。重打包后保留新摘要，按新候选重新验证。

```sh
python3 package.py both
shasum -a 256 build/Lite-Loop-* > build/SHA256SUMS
shasum -a 256 -c build/SHA256SUMS
python3 package.py runner
RUNNER=build/runner/Electron.app/Contents/MacOS/Electron
unset ELECTRON_RUN_AS_NODE
"$RUNNER" test/walks.cjs
"$RUNNER" test/workspace.cjs
"$RUNNER" test/navigation.cjs
"$RUNNER" test/interaction.cjs
../.venv/bin/python test/visual.py "$RUNNER" "$PACK"
../.venv/bin/python test/smoke.py "$RUNNER" "$OLD_SRC"
../.venv/bin/python test/observe.py "$RUNNER"
../.venv/bin/python test/issues.py "$RUNNER"
../.venv/bin/python test/verification.py "$RUNNER" "$PREVIOUS_CLI_SRC"
../.venv/bin/python test/config.py "$RUNNER"
../.venv/bin/python test/retro.py "$RUNNER"
../.venv/bin/python test/smoke.py "$RUNNER" --sample
```

- `PACK` 指向已核对的原版接入目录。`OLD_SRC` 指向基准提交 `d710cc41` 的 `src` 绝对路径。用 `git archive d710cc41 src` 从仓根导出后解至临时目录。缺此参数将跳过旧引擎复测。
- 复现小屏限制时，在运行上述四个回放脚本和两条 `smoke.py` 命令前执行 `export DESKTOP_TEST_SMALL_SCREEN=1`，完成后执行 `unset DESKTOP_TEST_SMALL_SCREEN`。测试将原生窗口限制在 1008 × 720 以内。回放和局部截图另设渲染视口并核对实际 CSS 宽高。采样沿用受限窗口和原预算。
- `navigation.cjs` 在独立的 `WebContentsView` 中检查 600 × 800 和 1440 × 920 两种布局。保持视图大小不变，将渲染缩放依次设为 125% 和 150%。页面宽度须在每次调整后 3 秒内分别达到 1152 和 960 CSS 像素，再检查搜索、焦点和横向溢出。系统缩放另在真机验收。
- `walks.cjs` 逐条输出 W01 到 P06 的入口、可见值断言。五种场景由组件测试和工作区切换覆盖。工作区、键盘和交互脚本验证下钻返回、焦点、输入法事件、四组外观、17 个宽度和渲染缩放。各业务脚本通过正式窗口连接真实 CLI 与隔离平台。逐条人工操作仍按接入包的走查表执行。
- `visual.py` 只接收可信原版包。先校验材料，再用同一个 Electron、相同操作和 1440 × 920 内容区、2 倍像素比各拍一次离线 HTML 与候选。任一张 PNG 不同即失败。查看 `build/screens/parity.csv` 的 48 对摘要和 `diff.csv` 对原始 PNG 的逐图差异。原型与候选同环境一致时，共同出现的原图差异可归到渲染环境，不用像素占比掩盖改动。禁止改图放行。
- `build/slices/` 保存正式入口两种外观的连接区、旧版限制、缺少 CLI、保存确认、修订冲突、部分落盘。检查版本与刷新、选择文件与重检、目标层及工程影响、旧预览不能提交、失败目标和当前继承值。截图含临时路径，留在本机。
- 采样连续启动五轮。每轮核对四仓、16 条未结束与 4 条历史夹具，首屏及刷新各一次全域查询，十次切页不派生进程。超预算会报错。冷启动上限 Mac 1200 ms、Windows 1800 ms，本地协议分别 250、400 ms，单次切页上限 Mac 50 ms、Windows 150 ms，工作集 650 MiB，前端 800 KiB，每个压缩包 160 MiB。平台网络另测。

Windows 在 PowerShell 运行 `uv run --locked python test/windows.py`。需要 7-Zip 和 NSIS 3，CI 在缺少编译器时通过 Chocolatey 安装。Windows 作业构建 NSIS，解包比对正式入口，从隔离目录启动并观测 CLI 请求，再跑回放、交互、正式烟测和五轮采样。保存作业日志中的提交、摘要、输出及失败项。Linux 不启动桌面。Mac 真机验收与 Windows CI 分列。

## 安装、升级与回退

使用同一架构的可信前序试装包。可从仓根用 `git archive 6962e701 desktop` 导出 3.2，在独立临时目录解压，进入导出的 `desktop/` 锁定安装、构建后运行 `python3 package.py both`。两个版本均标为 2.0.0，用提交和文件摘要区分。先核对前序包与候选包摘要，关闭应用并处理窗口草稿。

```sh
../.venv/bin/python test/upgrade.py --previous "$OLD_BUILD/Lite-Loop-arm64.zip"
../.venv/bin/python test/upgrade.py --windows --previous "$OLD_BUILD/Lite-Loop-x64.exe"
```

`OLD_BUILD` 指向前序产物目录。Windows 将解释器换成 `..\.venv\Scripts\python.exe`。脚本仅替换临时目录中的应用，复用隔离用户目录，依次装旧版、升级、回退、移除，比对 CLI、个人偏好、登记和台账字节。Mac 通过系统入口启动 ZIP 里的应用。Windows 使用 `7z` 解包，只有在 Windows 运行才会启动 EXE。省略 `--previous` 只验证当前包。应用的查询会话使用内存分区，重启重新读取，不迁移业务缓存。

1. Mac 真机另从 DMG 拖入测试账户的应用程序目录，通过 Finder 打开。Windows 真机运行安装器，从开始菜单启动。逐次关闭应用，覆盖安装候选，再覆盖回前一包。Mac 移除测试应用，Windows 通过系统应用管理卸载。
2. 每步验证首次启动、断网、旧引擎、同用户目录再次启动与在途任务仍可继续。核对本机引擎、工程及已保存偏好未被安装器改写。恢复设置需逐项反向试算与确认，降级不撤销已保存配置。
3. 验收人从安装入口查未开工集合，打开设计核对原句，试调个人交付模型并核对影响工程，定位低号补结及未绑定摩擦。另测中文输入法、选区复制、读屏、系统缩放、浅深色与离线恢复。Windows 无物理桌面时将开始菜单、输入法、剪贴板、125% 和 150% 系统缩放、读屏及图形升级卸载列为挂起。
4. 按接入包验收表逐行记平台、版本与包摘要、入口、预期、实际、证据及问题去向。真机结果、自动化结果、待验项、主干确认、签名与发布各自记载。

## 日常维护

- 新命令、变体、允许层和角色随同引擎定义更新桌面映射。在仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_capabilities gate.tests.test_desktop_observe`。核对派发候选顺序、等待原因和下一步，保留反例。
- 在桌面目录运行 `pnpm test`。同数量改名、漏分类、删路由、放开受限操作、改设计令牌均要定位到具体项。页面主入口另由 `navigation.cjs` 检查。改动视觉时核对同环境截图，记录变更依据。
- 用 README 里的 CI 真值表测试复核必跑步骤跳过、失败和取消。每次改动仍跑仓根快检。回放夹具、现场数据和试装包不进入 Python 发行包。
