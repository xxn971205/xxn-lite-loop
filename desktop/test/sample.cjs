const { fail } = require('./harness.cjs')
const { app } = require('electron')
const { resolve } = require('node:path')
const { statSync } = require('node:fs')
const { setTimeout: delay } = require('node:timers/promises')
const assert = require('node:assert/strict')
const child = require('node:child_process')
const execFile = child.execFile
const calls = []
child.execFile = (file, args, options, done) => {
  const started = performance.now()
  const call = { verb: args.slice(0, 2).join(' ') }
  calls.push(call)
  return execFile(file, args, options, (error, stdout, stderr) => {
    call.code = error?.code ?? 0
    call.ms = Math.ceil(performance.now() - started)
    done(error, { stdout, stderr })
  })
}
app.setPath('userData', process.argv[2])
app.once('browser-window-created', (_, win) => {
  const run = code => win.webContents.executeJavaScript(code)
  win.webContents.once('did-finish-load', async () => {
    try {
      for (let i = 0; i < 200 && !await run("document.querySelector('.donut-label b')?.textContent === '16'"); i++) {
        await delay(10)
      }
      const start = Math.ceil(process.uptime() * 1000)
      assert.equal(await run("document.querySelectorAll('.projects-nav button').length"), 4)
      assert.equal(await run("document.querySelector('.donut-label b').textContent"), '16')
      const count = calls.length
      const pages = await run(`(${navigate})()`)
      assert.equal(calls.length, count)
      const metrics = app.getAppMetrics()
      const rss = Math.ceil(metrics.reduce((total, p) => total + p.memory.workingSetSize, 0) / 1024)
      await run("document.querySelector('[aria-label=刷新本机状态]').click()")
      for (let i = 0; i < 200; i++) {
        await delay(15)
        if (calls.length > count && !await run("document.body.innerText.includes('正在读取')")) break
      }
      assert.deepEqual(calls.map(c => c.verb), ['--version', 'desktop capabilities', 'desktop observe',
        '--version', 'desktop capabilities', 'desktop observe'])
      assert.ok(calls.every(c => c.code === 0))
      const size = ['app.js', 'app.css'].reduce((n, f) => n + statSync(resolve('build/app', f)).size, 0)
      console.log(JSON.stringify({ start, pages, rss, processes: metrics.length, size, calls }))
      const windows = process.platform === 'win32'
      assert.ok(start <= (windows ? 1800 : 1200), 'cold start')
      assert.ok(pages.length === 10 && Math.max(...pages) <= (windows ? 150 : 50), `page change ${JSON.stringify(pages)}`)
      const limit = windows ? 400 : 250
      assert.ok(calls.every(c => !c.verb.startsWith('desktop ') || c.ms <= limit),
        `local CLI (limit ${limit} ms) ${JSON.stringify(calls)}`)
      assert.ok(rss <= 650 && size <= 800 * 1024, 'memory or asset size')
      app.exit()
    } catch (e) {
      fail(e)
    }
  })
})
require('../build/app/main.cjs')

async function navigate() {
  const times = []
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve))
  for (const title of ['待我处理','需求池','运行与巡检','复盘中心','配置中心','工程管理','工具与帮助','工作台','需求池','工作台']) {
    const start = performance.now()
    document.querySelector('.navrow[aria-label="' + title + '"]').click()
    await frame()
    await frame()
    if (document.querySelector('h1')?.textContent !== title) throw Error(title)
    times.push(Math.round(performance.now() - start))
  }
  return times
}
