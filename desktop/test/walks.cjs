require('./harness.cjs')
const { app, BrowserWindow } = require('electron')
const assert = require('node:assert/strict')
const { resolve } = require('node:path')
const { pathToFileURL } = require('node:url')
const { setTimeout: delay } = require('node:timers/promises')

const observations = {
  W01: ['全部需求 20', '已结束 4', '16 未结束', '推进中 7', '已规划 5', '待规划 3', '已暂停 1'],
  W02: ['xxnbot 5', 'loop 4', 'personal 3', 'design 4'],
  W03: ['当前需求', '#482', '1 未结束'],
  W04: ['工程已查全 1/4', '离线跳过 1', '未查全 1', '未配置账号 1'],
  W05: ['已登记 4', '已绑定 4', '初始化就绪 4', '需求查询'],
  W06: ['上次以来', '需求与配置变化'],
  W07: ['xxnbot xxnBot-v2 5 1 2 / 2', 'loop xxn-lite-loop 4 1 1 / 2'],
  D01: ['未开工 · 8 条', '已规划 5 · 待规划 3', '全部未结束 · 16 条'],
  D02: ['#482', '需求设计 v1', '测试期望', '阶段拆分'],
  D03: ['需求目录 20 / 20', '#68', '设计 v1'],
  D04: ['待确认 2', '有阻塞 1', '确认合并', '确认设计'],
  D05: ['#491 主干冲突', '候选分支与目标分支有冲突'],
  D06: ['推进中 7', '#482', '环境验证', '待规划 3'],
  D07: ['全部需求 20', '未结束 16', '未开工 8'],
  C01: ['各工程生效值', '内置默认 个人偏好 工程覆盖'],
  C02: ['工程差异 4', 'xxnDesgin', '固定 1 项'],
  C03: ['我的个人偏好', '审稿上限', '2 轮'],
  C04: ['xxn-lite-loop', '2 轮', '沿用默认'],
  C05: ['5 个单独设置', '4 个沿用通用', '4 个使用默认', 'studio/forge'],
  C06: ['直行 定型 实证', '开工 免确认', '合主分支 确认'],
  C07: ['配置 4', '巡检间隔', '15 分钟 · 内置默认'],
  C08: ['追加顺序', '团队', '本机分仓', '我的个人提示'],
  C09: ['只读探测提示 2 条', '先核对最近一次检查时间', '保留上次承诺的时间点'],
  C10: ['xxnBot-v2 团队 · 本机分仓', 'xxn-lite-loop 团队'],
  R01: ['当前会话 4', '主线 3 群跟进 1'],
  R02: ['调度与排队', '全机并发与等待原因'],
  R03: ['#482 · 实证', '需求设计 v1', '验收与合并'],
  R04: ['默认轨道', '允许代合主干', '无检查时允许合并', '4 个工程有分支轨道'],
  R05: ['巡检与恢复', '只读', '预览', '写入'],
  R06: ['阶段 3.1', '阶段交付 studio/forge @high +1', '群跟进 工具默认'],
  L01: ['新增 1 · 补结 1 · 首次 1', 'xxn-personal 首次盘点'],
  L02: ['补盘 #452，水位仍为 #458', '未安排单项复盘'],
  L03: ['全部摩擦 · 5', '未绑定工程 1'],
  L04: ['全局便签原文', '拟转单', '拟标记已处理'],
  L05: ['跨仓交付与验收复盘', '2 条来源需求 · 4 项建议'],
  L06: ['R1 · Loop 已转单', '已验证', '已采纳', 'R4', '待核实'],
  L07: ['全部 4 完成 3 暂停 0 放弃 1', '#314 完成'],
  P01: ['待我处理', '未开工 8'],
  P02: ['阅读 原文 复制全文', '目录', '原句'],
  P03: ['按角色 按模型', '调整模型'],
  P04: ['待确认 2', '有阻塞 1'],
  P05: ['示例数据', '所有记录与配置为示例', '设计示例 12 / 12', '需求原文 8 份'],
  P06: ['未开工 8', '巡检间隔', '15'],
}

app.setPath('userData', resolve('build/walk-profile'))
app.whenReady().then(async () => {
  const { tasks } = await import(pathToFileURL(resolve('prototype/fixtures/scenarios.js')).href)
  assert.deepEqual(Object.keys(observations), tasks.map(t => t.id))
  const win = new BrowserWindow({ show: false, width: 1440, height: 920, useContentSize: true,
    enableLargerThanScreen: true, webPreferences: { partition: 'walks', backgroundThrottling: false } })
  const wc = win.webContents
  const js = code => wc.executeJavaScript(code)
  const errors = []
  wc.on('console-message', e => { if (e.level === 'error') errors.push(e.message) })
  for (const { id, to } of tasks) {
    await win.loadURL('about:blank')
    await win.loadFile(resolve('build/replay/index.html'), { hash: to })
    await js('document.fonts.ready.then(() => true)')
    await delay(100)
    if (id === 'P05') {
      await js('document.querySelector(".snapshot").click()')
      await delay(60)
    }
    const text = await js(`(document.querySelector('dialog[open]') || document.querySelector('.canvas'))?.innerText.replace(/\\s+/g,' ') || ''`)
    const missing = observations[id].filter(s => !text.includes(s))
    if (missing.length) errors.push(id + ' ' + to + ' missing ' + missing.join(', '))
    else console.log(id, to, observations[id].join(' / '))
    assert.equal(await js('typeof window.loop'), 'undefined')
  }
  assert.deepEqual(errors, [])
  app.exit()
}).catch(error => { console.error(error); app.exit(1) })
