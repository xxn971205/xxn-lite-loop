const { app, dialog } = require('electron')
const { join } = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')
const assert = require('node:assert/strict')

app.setPath('userData', join(process.argv[2], 'profile'))
app.once('browser-window-created', (_event, win) => {
  const wc = win.webContents
  const errors = []
  wc.on('console-message', ({ level, message }) => {
    if (level === 'error') errors.push(message.slice(0, 150))
  })
  const external = []
  wc.session.webRequest.onCompleted(({ url }) => {
    if (/^https?:/.test(url)) external.push(url)
  })
  const run = code => wc.executeJavaScript(code)
  async function check(code) {
    for (let i = 0; i < 60; i++) {
      if (await run(code)) return
      await delay(50)
    }
    throw Error(code + ' ' + JSON.stringify(errors) + ' ' + await run('document.body.innerText.slice(0,100)'))
  }
  wc.once('did-finish-load', async () => {
    try {
      await check("document.querySelectorAll('.projects-nav button').length === 4")
      console.log('status.v1 rendered four repositories in', process.uptime() * 1000, 'ms')
      assert.deepEqual(await run('Object.keys(window.loop).sort()'), ['select', 'status'])
      assert.ok(await run("!window.require && !window.process && Object.isFrozen(window.loop)"))
      for (const title of ['工作台','待我处理','需求池','运行与巡检','复盘中心','配置中心','工程管理','工具与帮助']) {
        await run(`document.querySelector('.navrow[aria-label="${title}"]').click()`)
        await check(`document.querySelector('h1')?.textContent === '${title}'`)
        if (title === '需求池') {
          await check("document.body.innerText.includes('隔离标记 <img')")
          assert.equal(await run("document.querySelectorAll('img, script:not([src])').length"), 0)
        }
      }
      assert.deepEqual(errors, [])
      await run(`window.blocks = []
        document.addEventListener('securitypolicyviolation', e => blocks.push(e.violatedDirective))
        const img = new Image()
        img.src = 'https://example.invalid/blocked'
        const script = document.createElement('script')
        script.textContent = 'window.wasExecuted = true'
        document.body.append(script)
        window.open('https://example.invalid/')
        location.href = 'https://example.invalid/'
        true`)
      await check("blocks.includes('img-src') && blocks.includes('script-src-elem')")
      assert.ok(await run("location.protocol === 'file:' && !window.wasExecuted"))
      await assert.rejects(wc.session.fetch('https://example.invalid/resource'), /ERR_BLOCKED_BY_CLIENT/)
      assert.deepEqual(external, [])
      process.env.LOOP_STORE = join(process.argv[2], 'empty.json')
      await run("document.querySelector('[aria-label=刷新本机状态]').click()")
      await check("document.querySelector('.projects-nav') && !document.querySelector('.projects-nav button')")
      assert.deepEqual(await run('Object.keys(localStorage)'), [])
      assert.ok(await run("!document.body.innerText.includes('隔离标记')"))
      process.env.LOOP_STORE = join(process.argv[2], 'store.json')
      process.env.PATH = process.argv[2]
      await run("document.querySelector('[aria-label=刷新本机状态]').click()")
      await check("document.body.innerText.includes('未找到本机 Loop')")
      assert.ok(await run("!document.body.innerText.includes('隔离标记') && !document.querySelector('.nav')"))
      dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [process.env.SMOKE_CLI] })
      await run("document.querySelector('.connect .primary').click()")
      await check("document.querySelectorAll('.projects-nav button').length === 4")
      console.log('8 areas, sandbox, external content, missing CLI and native picker result OK')
      app.exit()
    } catch (error) {
      console.error(error)
      app.exit(1)
    }
  })
})
require('../build/app/main.cjs')
