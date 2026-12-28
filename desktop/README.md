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

`pnpm build` 重建 `dist/`，产出 Preact 模块 `runtime.js`、样式 `runtime.css` 和设计变量 `tokens.json`。这一步供桌面外壳复用，尚不生成安装包。

## 核对原型来源

基准为「Lite-Loop-桌面接入」公开原型 2.0。[来源清单](prototype/sources.json) 记录原包内 `校验/原型清单.json` 的 SHA-256 和各文件摘要。源路径为 `Lite-Loop/source/` 加清单相对路径，验收文件去掉 `fixtures/` 前缀。要复核原包，在同版干净交接目录执行 `python3 -I -B -X utf8 核验.py --unit 3.1`，再核对原型清单摘要。日常构建仅用仓内文件。

- 原型 `base.css`、`panels.css` 与 `design.mjs` 生成变量。构建对照冻结的 `prototype/tokens.json`，差异定位到字段，生成物不会覆盖基准。
- Preact 11.2.0 和 hooks 随源保留 [MIT 许可证](prototype/vendor/PREACT-LICENSE.txt)，构建将原文写入模块。原型版本依据为原包 `source/README.md` 和 `source/build.mjs`。
- [合成输入](prototype/fixtures/demo.js) 提供 daily、single、partial、planned、idle 五种场景。[43 条走查](prototype/fixtures/scenarios.js) 以编号关联路线、步骤和预期。P05 对应图 37。测试核对合成数量、路径清单和产物隔离，不代表已执行界面走查。
- `prototype/fixtures/` 只供验收。运行入口不导入该目录。无需本机快照、个人草稿或原型采集脚本。
