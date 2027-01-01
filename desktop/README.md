# Lite Loop 工作台 2.0 桌面构建

在仓根运行以下命令。Python 使用仓库锁定环境。桌面使用 Node.js ≥22.6 和 `package.json` 指定的 pnpm 10.28.2。若通过 Corepack 管理 pnpm，可将下列 `pnpm` 换成 `corepack pnpm`。

```sh
uv sync --locked
uv run --locked python -m gate.probes.desktop_isolation
uv run --locked python -m unittest gate.tests.test_scaffold_and_boundary.TestExhaustiveBoundaryAndRunnerList -k desktop -k ci_ -k packaging
cd desktop
pnpm install --frozen-lockfile
pnpm build
pnpm test
```

隔离检查构建 wheel 和 sdist，分别在空环境离线安装。安装和运行时 PATH 只含该环境的程序目录。两次安装都要通过帮助、运行依赖和 `status.v1` 校验。CI 按平台独立核对[必跑步骤](ci/action.yml)，取消、跳过或缺结果都会阻断放行。

`pnpm build` 重建 `dist/`，产出 Preact 模块 `runtime.js`、样式 `runtime.css` 和设计变量 `tokens.json`。同时生成正式入口 `build/app`，以及独立的 `build/replay` 和 `build/spec` 两个验收入口。

## 核对原型来源

基准为「Lite-Loop-桌面接入」公开原型 2.0。[来源清单](prototype/sources.json) 记录原包内 `校验/原型清单.json` 的 SHA-256 和各文件摘要。源路径为 `Lite-Loop/source/` 加清单相对路径，验收文件去掉 `fixtures/` 前缀。要复核原包，在同版干净交接目录执行 `python3 -I -B -X utf8 核验.py --unit 3.2`，再核对原型清单摘要。日常构建仅用仓内文件。

- 原型 `base.css`、`panels.css` 与 `design.mjs` 生成变量。构建对照冻结的 `prototype/tokens.json`，差异定位到字段，生成物不会覆盖基准。
- Preact 11.2.0 和 hooks 随源保留 [MIT 许可证](prototype/vendor/PREACT-LICENSE.txt)，构建将原文写入模块。原型版本依据为原包 `source/README.md` 和 `source/build.mjs`。
- [合成输入](prototype/fixtures/demo.js) 提供 daily、single、partial、planned、idle 五种场景。[43 条走查](prototype/fixtures/scenarios.js) 以编号关联路线、步骤和预期。P05 对应图 37。单测核对合成数量、路径清单和产物隔离。下方另列界面实测范围。
- `prototype/fixtures/` 只供验收。运行入口不导入该目录。无需本机快照、个人草稿或原型采集脚本。

## 运行桌面定向检查

群跟进的默认执行方式仅在个人层可改，下次开始生效。运行列表和详情显示本次选择。只有本轮唯一认领、方式和新鲜可信的宿主快照一致才显示已接手。点进会话可核对有效摘要和承诺，数字按需求累计。列表和详情把缺失的计数显示为“未提供”，有记录数且为零时显示 0。

先执行上方构建步骤。以下命令在 `desktop/` 执行。用仓库虚拟环境的 Python 运行 `test/roundtrip.py`，逐一验证 41 项偏好的 65 个允许层组合。每次设值和删键后用新进程核对引擎回读。首次运行需要 curl 下载 Electron 45.0.0。也可预置官方 `electron-v45.0.0-darwin-arm64.zip` 或 `electron-v45.0.0-win32-x64.zip` 到 `build/`。[打包脚本](package.py) 在解压前核对固定 SHA-256。验收运行时独立解压到 `build/runner/`。

macOS arm64 使用以下命令。`PACK` 指向通过核验的交接包根目录。只有逐屏对照需要它。

```sh
python3 package.py runner
RUNNER=build/runner/Electron.app/Contents/MacOS/Electron
../.venv/bin/python test/smoke.py "$RUNNER"
../.venv/bin/python test/observe.py "$RUNNER"
../.venv/bin/python test/issues.py "$RUNNER"
../.venv/bin/python test/verification.py "$RUNNER"
../.venv/bin/python test/retro.py "$RUNNER"
../.venv/bin/python test/config.py "$RUNNER"
env -u ELECTRON_RUN_AS_NODE "$RUNNER" test/interaction.cjs
env -u ELECTRON_RUN_AS_NODE "$RUNNER" test/workspace.cjs
../.venv/bin/python test/smoke.py "$RUNNER" --sample
env -u ELECTRON_RUN_AS_NODE "$RUNNER" test/replay.cjs "$PACK"
```

Windows x64 在 PowerShell 中运行下列命令。固定渲染的逐像素对照以 macOS 为基准。

```powershell
py -3 package.py runner
..\.venv\Scripts\python.exe test\smoke.py build\runner\electron.exe
..\.venv\Scripts\python.exe test\observe.py build\runner\electron.exe
..\.venv\Scripts\python.exe test\issues.py build\runner\electron.exe
..\.venv\Scripts\python.exe test\verification.py build\runner\electron.exe
..\.venv\Scripts\python.exe test\retro.py build\runner\electron.exe
..\.venv\Scripts\python.exe test\config.py build\runner\electron.exe
```

- [正式入口烟测](test/smoke.py) 启动构建后的主进程和预加载层。真实 CLI 在临时主目录查询本地模拟平台的 4 仓 20 单，随后切换到空账本。测试核对八区、输入内容按文字显示、外联阻断、缺失 CLI 和手选结果。测试替代系统选择框的返回值。未操作用户工程、登录账号或原生选择框。
- [运行与巡检](test/observe.py) 从正式窗口走查 W07、R01、R02、R03、R06。隔离夹具包含跨组主线、独立跟进、仅宿主占用、未归属会话、候选与排队。核对角色草稿、任务跳转和返回筛选后，将快照调到过期再刷新。仓根用 `uv run --locked python -m unittest gate.tests.test_desktop_observe gate.tests.test_desktop_repos gate.tests.test_two_tier_concurrency` 对照调度结果并核对缓存、冷却文件。
- [需求与待办](test/issues.py) 通过正式入口检查首次全文检索、跨仓同号、无权提示、嵌套返回、回复草稿和外部内容隔离。仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_issue`，用隔离 HTTP 响应走 GitHub 与 GitLab 适配器，核对版本、权限和证据。真实账号、原生输入法、系统剪贴板及安装包留给环境验证。
- [复验依据与改计划](test/verification.py) 用正式窗口对照同一隔离台账的 CLI 结果。覆盖多仓基线、证据定位、授权、改动检查、迟到响应、断网与无权。600 × 800 深色和 1440 × 920 浅色截图保存在 `build/slices/verification-*.png`。在命令末尾追加前一版 CLI 4.4.1 的 `src` 绝对路径，可复核缺少复验能力时的原文和草稿。操作见[在工作台核对复验范围](../docs/try-it.md#在工作台核对复验范围)。
- [复盘与改进](test/retro.py) 在正式窗口核对候选、未绑定摩擦、草稿、跨仓报告、切换版本与外部内容隔离。仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_retro` 检查单项回执、覆盖缺口和凭据归属。见[本机文件格式](../docs/try-it.md#核对复盘与改进凭据)。
- [偏好保存](test/save.cjs) 由同一 `test/config.py` 驱动，追加 `--save-only` 可单独运行。通过正式窗口和真实引擎测试修订冲突、连点、部分落盘与未完成项恢复、模型换序。只在临时测试进程注入工程写失败和个人先写的顺序。仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_apply` 核对全部允许层、并发、回读和权限。详见[保存与恢复偏好](../docs/try-it.md#保存与恢复偏好)。
- **本机登记**。`test/config.py` 还会按单仓确认代合开关和移除默认轨道，检查实际值及其他登记不变。仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_apply.SaveRegistration` 验证四项往返、过期、拒写与恢复。隔离平台夹具另测开关关闭再开启后，有效、缺少及目标过期的授权。
- [配置与原文](test/config.py) 通过正式入口读取四个临时登记仓，检查 3 项值差异、1 项来源差异、全仓例外、角色继承、偏好原文、分层与合并检索、切仓和无效文件。复制使用内存替身。同一入口还验证模型候选换序与用途、两层续改和撤销、筛选外影响、三档新路线、巡检间隔与提示清空，核对配置原始字节。桌面通过标准输入调用 `loop desktop config-preview --schema desktop.v1 --json`，仅展示同一快照的[试算结果](../docs/try-it.md#试算偏好草稿)。仓根运行 `uv run --locked python -m unittest gate.tests.test_desktop_config` 核对声明、修订摘要、旧键、工作树回退和文件隔离。桌面按需用 `loop desktop config-read --schema desktop.v1 --json` 读取原文。仅在窗口内查阅，勿将结果写入日志或共享材料。
- [交互检查](test/interaction.cjs) 走查 P01、P02、P03、P04、P06 的定向步骤。检查组词事件、焦点返回、正文检索、字号和原文切换，核对日常与准备开工场景。角色、模型弹窗、工程与轨道及待办覆盖 336 到 1580 的 17 个宽度、深浅主题与舒适、紧凑四组外观。原生输入法、实际剪贴板、系统缩放和读屏留给环境验证。
- [逐屏回放](test/replay.cjs) 按[画面清单](test/screens.json)校验参考 PNG 摘要，清空独立内存会话的演示偏好，逐屏新开窗口，执行附加操作并核对页面或搜索词。可在包目录参数后加图号，如 `06 17 34`。全跑生成 `build/screens/01.png` 至 `48.png` 和 `diff.csv`。不要把个人快照放进回放目录。
- [首次差异记录](test/first-diff.csv) 来自 macOS arm64、Electron 45、中文系统、1440 × 920 内容区和 2 倍像素比。每图比较 5,299,200 个像素，未过滤任何区域。图 36、37、45 是规范页，34、35 是 Windows 外观预览。图 06、09、13、14、21、26、27、35、42、44、46、48 的弹层有大面积低幅色差，单通道最大差 3 到 10。其余 36 张各有 500 到 1,576 个不同像素。首次排查发现隐藏窗口缺焦点框，回放已开启焦点模拟并用鼠标事件进入相应弹窗。差异记录供后续复查，未据像素比例判定通过。同环境重拍的方法和实机待验项见[候选复核](candidate.md)。

### 工具目录与旧版兼容

`pnpm test` 通过仓根的锁定 Python 环境读取配套引擎目录，按路由、示例、字段约束和层级核对原型。修改命令参数时检查 [CLI 变体清单](../gate/tests/fixtures/desktop_cli.txt) 指出的差异，核对实际后果、角色和桌面去向后更新对应行。用 `uv run --locked python -m unittest gate.tests.test_desktop_capabilities` 在仓根复查。

正式入口烟测逐项打开工具、展开字段，按配套引擎的 `desktop.v1` 目录核对工具数量和每个字段名（含 `follow.mode`），并检查两条停用转向。复制使用内存替身，不更改系统剪贴板。要验证刷新后仍保留草稿，在烟测命令最后追加可信旧版引擎的 `src` 绝对路径。测试仅在隔离子进程切换源码，保留同一负责人和模拟平台。

## 打出双端试装候选

按[候选复核清单](candidate.md)记录提交与摘要，执行升级和回退。先运行 `pnpm build` 和 `pnpm test`。打包只复制 `build/app`。macOS 使用系统打包工具，Windows 安装器需要可用的 NSIS 3 编译器 `makensis`，也可用环境变量 `MAKENSIS` 指定其位置。

```sh
python3 package.py mac
../.venv/bin/python test/launch.py
python3 package.py win
```

在装有 NSIS 的 Mac 上也可一次执行 `python3 package.py both`。Windows 本机用 `py -3 package.py win`。脚本输出大小和 SHA-256。安装包均无发行签名或公证。macOS 仅做本机运行所需的临时签名。

| 文件 | 操作 |
| --- | --- |
| `build/Lite-Loop-arm64.dmg` | 打开磁盘映像，将 Lite Loop 拖入应用程序 |
| `build/Lite-Loop-arm64.zip` | 解压后打开 Lite Loop.app。上方 launch.py 用系统入口在中文带空格的临时目录启动此包，验证 PATH 外探测与父环境干扰 |
| `build/Lite-Loop-x64.exe` | 安装至当前用户的 Programs 目录，从开始菜单打开 Lite Loop。通过系统应用管理卸载 |

启动时只查找本机已有的 `loop` 或 `loop.exe`。在 PATH 和用户的 `.local/bin` 查找，macOS 也检查常见安装目录。若未找到，选择可信的 Loop 可执行文件或重新检测。主进程先核对版本与能力。配套引擎使用 `loop desktop observe --schema desktop.v1 --json` 同轮读取登记、进度、会话、名额和巡检信号。点击**读取历史**才请求 `--include-ended`。缺少观测能力时回退到 `desktop repos`，只核对台账会话。更早版本使用 `status --json`，只能列出状态涉及的工程。接入预览由系统选择框提供主检出目录。渲染进程不能提交命令或路径。配套引擎支持经试算确认的偏好与登记保存。旧版或能力无法核对时保留查阅入口，停用保存。正文由 `desktop issue-read` 按需查询，仅限本轮查全的主仓和可见单号。刷新会取消旧请求。

[工程走查](test/workspace.cjs) 使用同源回放入口核对 W01 至 W06 和 D01。[采样](test/sample.cjs) 在隔离目录启动五次正式入口，记录前台查询、十次切页和进程工作集。Windows 在烟测命令后追加 `--sample`。使用本地模拟平台，数据不代表远端网络耗时。当前窗口内按身份和历史模式保留比较依据，退出即丢弃。只有两次都查全的工程参与比较。工程配置变化目前比较四个登记字段。
