const { viewport, fail } = require('./harness.cjs')
const { app, dialog } = require('electron')
const { execFileSync } = require('node:child_process')
const { join, delimiter } = require('node:path')
const { readFileSync, writeFileSync, existsSync } = require('node:fs')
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
  async function checkLiveTotal() {
    wc.sendInputEvent({ type: 'mouseMove', x: 0, y: 0 })
    await check(`document.querySelector('.donut-label small')?.textContent === '未结束' &&
      document.querySelector('.donut-label b')?.textContent === '16'`)
  }
  wc.once('did-finish-load', async () => {
    try {
      await check("document.querySelectorAll('.projects-nav button').length === 4")
      console.log('status.v1 rendered four repositories in', process.uptime() * 1000, 'ms')
      await require('./slices.cjs')(win, '01', '.toolbar', ['刷新本机状态'])
      await viewport(wc, 1440, 920)
      assert.ok(await run("document.querySelector('.snapshot time')?.getClientRects().length && document.querySelector('.snapshot time').textContent && document.querySelector('.snapshot').textContent.includes('本机 Loop')"))
      assert.deepEqual(await run('Object.keys(window.loop).sort()'), ['cancelIssue', 'config', 'configApply', 'configPreview', 'finishScan', 'history', 'issue', 'preview', 'retro', 'select', 'status', 'verification'])
      assert.ok(await run("!window.require && !window.process && Object.isFrozen(window.loop)"))
      for (const title of ['工作台','待我处理','需求池','运行与巡检','复盘中心','配置中心','工程管理','工具与帮助']) {
        await run(`document.querySelector('.navrow[aria-label="${title}"]').click()`)
        await check(`document.querySelector('h1')?.textContent === '${title}'`)
        if (title === '配置中心') {
          assert.deepEqual(await run(`(${settingsTools})()`), [
            ['loop config check --repo-dir . --json', true],
            ['loop config template --scope json', true],
          ])
          console.log('R05: both configuration shortcuts show verified tool details')
        }
        if (title === '需求池') {
          await check("document.body.innerText.includes('隔离标记 <img')")
          assert.equal(await run("document.querySelectorAll('img, script:not([src])').length"), 0)
        }
      }
      const catalog = JSON.parse(execFileSync(process.env.SMOKE_CLI,
        ['desktop', 'capabilities', '--schema', 'desktop.v1', '--json']))
      const { tools, fields } = await run(`(${toolWalk})()`)
      assert.equal(tools, catalog.tools.length)
      assert.deepEqual(fields.sort(), catalog.fields.map(f => f.key).sort())
      console.log(`R05: ${tools} dialogs and simulated copies, ${fields.length} fields and 2 redirects OK`)
      await run("document.querySelector('.navrow[aria-label=工作台]').click()")
      await checkLiveTotal()
      await run("document.querySelector('.coverage-line .link').click()")
      await check("document.querySelector('.history-jump')?.textContent.includes('4')")
      assert.equal(await run("document.querySelector('.distribution-switch b').textContent"), '20')
      assert.equal(await run("window.loop.verification(2, 'sample/project-0#5', null).then(r => r?.state)"), 'unknown')
      await run("document.querySelector('.history-jump').click()")
      await check("document.querySelectorAll('.issue-line').length === 4")
      await run("document.querySelector('.coverage-line .link').click()")
      await check("document.body.innerText.includes('仅含未结束需求')")
      await run("document.querySelector('.navrow[aria-label=工作台]').click()")
      await checkLiveTotal()
      console.log('On demand: 16 live, 20 total, 4 ended, back to live OK')
      const config = process.env.LOOP_CONFIG
      const original = readFileSync(config, 'utf8')
      const checkout = join(process.argv[2], '新工程')
      process.env.PATH += delimiter + process.env.SMOKE_GIT
      dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [checkout] })
      await run("document.querySelector('.navrow[aria-label=工程管理]').click()")
      await check("document.querySelectorAll('.access-line').length === 4")
      await run("document.querySelector('[aria-label=接入新工程]').click()")
      await check("!!document.querySelector('dialog .outline')")
      await run("document.querySelector('dialog .outline').click()")
      await check("document.querySelector('dialog').innerText.includes('单仓或多仓')")
      assert.equal(readFileSync(config, 'utf8'), original)
      assert.equal(existsSync(join(checkout, '.xxn-loop')), false)
      await run("document.querySelector('dialog [aria-label=关闭]').click()")
      for (const change of [{ host: 'other.example' }, { owner: 'other' }]) {
        writeFileSync(config, JSON.stringify({ ...JSON.parse(original), ...change }))
        await run("document.querySelector('[aria-label=刷新本机状态]').click()")
        await check("document.querySelector('h1').innerText === '工作台' && !document.body.innerText.includes('正在读取')")
        assert.equal(await run("!!document.querySelector('.change-open')"), false)
        if (change.owner) assert.ok(await run("!document.body.innerText.includes('隔离标记')"))
        await run("document.querySelector('.navrow[aria-label=工程管理]').click()")
        await check("document.querySelector('h1').innerText === '工程管理'")
      }
      writeFileSync(config, original)
      await run("document.querySelector('[aria-label=刷新本机状态]').click()")
      await checkLiveTotal()
      console.log('Native preview result, no registration writes, site and owner changes OK')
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
      await check("document.querySelectorAll('.projects-nav button').length === 4 && document.body.innerText.includes('暂无在办需求')")
      assert.deepEqual(await run('Object.keys(localStorage)'), [])
      assert.ok(await run("!document.body.innerText.includes('隔离标记')"))
      process.env.LOOP_STORE = join(process.argv[2], 'store.json')
      process.env.PATH = process.argv[2]
      await run("document.querySelector('[aria-label=刷新本机状态]').click()")
      await check("document.body.innerText.includes('未找到本机 Loop')")
      assert.ok(await run("!document.body.innerText.includes('隔离标记') && !document.querySelector('.nav')"))
      await require('./slices.cjs')(win, '02', '.connect .box', ['重新检测', '选择可执行文件…', '已检查的路径'])
      dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [process.env.SMOKE_CLI] })
      await run("document.querySelector('.connect .primary').click()")
      await check("document.querySelectorAll('.projects-nav button').length === 4")
      if (process.env.SMOKE_OLD_SRC) {
        await run(`(${makeDraft})()`)
        await check("document.body.innerText.includes('降级前的窗口草稿')")
        process.env.PYTHONPATH = process.env.SMOKE_OLD_SRC
        await run("document.querySelector('[aria-label=刷新本机状态]').click()")
        await check("document.body.innerText.includes('未能核对本机能力')")
        assert.ok(await run("document.body.innerText.includes('降级前的窗口草稿')"))
        assert.equal(await run("document.querySelectorAll('.projects-nav button').length"), 4)
        await require('./slices.cjs')(win, '01-old', '.coverage-line', ['当前连接不支持保存'])
        console.log('Old engine: status and draft retained on downgrade')
      }
      console.log('8 areas, sandbox, external content, missing CLI and native picker result OK')
      app.exit()
    } catch (error) {
      fail(error)
    }
  })
})
require('../build/app/main.cjs')

async function settingsTools() {
  const step = () => new Promise(resolve => setTimeout(resolve, 0))
  async function click(selector, label = '') {
    const button = [...document.querySelectorAll(selector)].find(b => b.textContent.includes(label))
    if (!button) throw Error(selector + ' ' + label)
    button.click()
    await step()
  }
  async function inspect(label) {
    await click('.settings button', label)
    const dialog = document.querySelector('dialog[open]')
    const verified = dialog.innerText.includes('恢复建议') && !dialog.innerText.includes('尚未核实')
    const cmd = dialog.querySelector('pre').textContent
    await click('dialog [aria-label=关闭]')
    return [cmd, verified]
  }
  const check = await inspect('校验命令')
  await click('.config-head button', '工程与轨道')
  await click('.project-register button')
  const track = await inspect('默认轨道')
  await click('.projects-nav [aria-pressed=true]')
  return [check, track]
}

async function toolWalk() {
  const find = selector => document.querySelector(selector)
  const step = () => new Promise(resolve => setTimeout(resolve, 0))
  const input = find('[aria-label=搜索工具]')
  const search = async query => {
    input.value = query
    input.dispatchEvent(new Event('input', { bubbles: true }))
    await step()
  }
  const snippets = new Set()
  const fields = []
  let copied
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
    writeText: async value => { copied = value },
  } })
  for (const category of document.querySelectorAll('.tool-layout nav button')) {
    category.click()
    await step()
    for (const button of document.querySelectorAll('.tool-layout .fieldline')) {
      button.click()
      await step()
      const dialog = find('dialog[open]')
      const snippet = dialog.querySelector('pre').textContent
      if (!dialog.innerText.includes('恢复建议') || dialog.querySelector('input, textarea') ||
          dialog.querySelectorAll('button').length !== 2) throw Error(snippet)
      for (const detail of dialog.querySelectorAll('details')) {
        const summary = detail.querySelector('summary')
        summary.click()
        if (!detail.open || !detail.innerText.includes('默认')) throw Error(detail.innerText)
        fields.push(summary.textContent.split(' · ').at(-1))
      }
      dialog.querySelector('.code button').click()
      await step()
      if (copied !== snippet) throw Error('Copy mismatch ' + snippet)
      snippets.add(snippet)
      dialog.querySelector('[aria-label=关闭]').click()
      await step()
    }
  }
  delete navigator.clipboard
  for (const [q, name] of [['loop ask', '调度记录提问'], ['loop problem', '记录问题'],
    ['合并', '基线、联调与主干'], ['恢复', '同步与补账']]) {
    await search(q)
    const result = find('.tool-layout').innerText
    if (!result.includes(name) || (q.startsWith('loop') && !result.includes('已停用'))) throw Error(q)
  }
  return { tools: snippets.size, fields }
}

async function makeDraft() {
  document.querySelector('[aria-label=新建需求]').click()
  await new Promise(resolve => setTimeout(resolve, 20))
  const input = document.querySelector('#draft-name')
  input.value = '降级前的窗口草稿'
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await new Promise(resolve => setTimeout(resolve, 20))
  const repo = document.querySelector('select[aria-label=主仓]')
  repo.selectedIndex = 1
  repo.dispatchEvent(new Event('change', { bubbles: true }))
  await new Promise(resolve => setTimeout(resolve, 20))
  document.querySelector('dialog footer .primary').click()
}
