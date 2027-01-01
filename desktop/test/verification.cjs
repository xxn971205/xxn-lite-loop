const { app } = require('electron')
const { mkdirSync, readFileSync, writeFileSync, copyFileSync } = require('node:fs')
const { join } = require('node:path')
const assert = require('node:assert/strict')
const { setTimeout: delay } = require('node:timers/promises')
const { viewport, fail } = require('./harness.cjs')
const root = process.argv[2]
const expected = JSON.parse(readFileSync(join(root, 'expected.json')))
const draft = readFileSync(join(root, 'draft.md'), 'utf8')
const ledger = process.env.LOOP_STORE
const original = readFileSync(ledger)
app.commandLine.appendSwitch('force-prefers-reduced-motion')
app.setPath('userData', join(root, 'profile'))
app.once('browser-window-created', (_, win) => {
  const wc = win.webContents
  const js = code => wc.executeJavaScript(code)
  const errors = []
  wc.on('console-message', ({ level, message }) => {
    if (level === 'error') errors.push(message)
  })
  async function check(code) {
    for (let n = 0; n < 160; n++) {
      if (await js(code)) return
      await delay(50)
    }
    throw Error(code + ' ' + errors + ' ' + await js('document.body.innerText.slice(-600)'))
  }
  const visible = text => check('document.body.innerText.includes(' + JSON.stringify(text) + ')')
  async function click(selector, label = '') {
    const node = `[...document.querySelectorAll('${selector}')].find(n=>n.textContent.includes(${JSON.stringify(label)}))`
    await check('!!' + node)
    await js(`{const n=${node}; n.focus(); n.click()}`)
    await delay(50)
  }
  async function type(selector, value) {
    await js(`{const n=document.querySelector('${selector}'); n.value=${JSON.stringify(value)}; n.dispatchEvent(new Event('input',{bubbles:true}))}`)
  }
  async function close() {
    await js("Array.from(document.querySelectorAll('dialog[open]')).at(-1).requestClose()")
    await delay(100)
  }
  async function refresh(name) {
    await close()
    await close()
    if (name) copyFileSync(join(root, name + '.json'), ledger)
    else writeFileSync(ledger, original)
    await click('[aria-label=刷新本机状态]')
    await check("!document.body.innerText.includes('正在读取…')")
    await open()
  }
  async function enter(selector) {
    await check(`!!document.querySelector('${selector}')`)
    await js(`document.querySelector('${selector}').focus()`)
    for (const type of ['keyDown', 'keyUp']) {
      await wc.debugger.sendCommand('Input.dispatchKeyEvent', {
        type, key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: type === 'keyDown' ? '\r' : '',
      })
    }
    await delay(100)
  }
  async function open() {
    await click('.finder')
    await type('.searchbox input', '#1')
    await click('.search-results button', 'demo #1')
    await click('.drawer-tabs button', '进展')
  }
  wc.once('did-finish-load', async () => {
    try {
      await open()
      await visible('业务必验 2')
      assert.equal(await js("window.loop.verification(1, 'another/repo#1', null)"), null)
      assert.equal(await js("window.loop.verification(1, 'xiet0104/demo#1', {path:'file'})"), null)
      await click('.drawer button', '重新规划')
      await type('.drawer textarea', draft)
      await click('.drawer button', '预估复验')
      await visible('最多重跑 ' + expected.estimate.counts.maximum + ' 项')
      await visible('实际必验待定')
      assert.deepEqual(readFileSync(ledger), original)
      console.log('TE-11: plan preview aligned with CLI, ledger unchanged')
      await type('.drawer textarea', '{"version":1}')
      await check("!document.body.innerText.includes('实际必验待定')")
      await click('.drawer button', '预估复验')
      await visible('计划不合法')
      assert.equal(await js('document.activeElement.value.slice(document.activeElement.selectionStart, document.activeElement.selectionEnd)'), 'version')
      await type('.drawer textarea', draft)
      await click('.drawer button', '预估复验')
      await type('.drawer textarea', draft + ' ')
      await delay(1100)
      await check("!document.body.innerText.includes('实际必验待定')")
      await click('.drawer button', '预估复验')
      await visible('实际必验待定')
      copyFileSync(join(root, 'after.json'), ledger)
      await click('.drawer button', '预估复验')
      await visible('基线已变化')
      assert.ok(await js("!document.body.innerText.includes('实际必验待定')"))
      await refresh('after')
      await visible('业务必验 1 · 可复用 1')
      await visible('等待阶段 4')
      await click('.timeline button', '3.2#1')
      await check("document.querySelector('[data-impact][open]')?.innerText.includes('TE-1')")
      await click('.drawer-tabs button', '进展')
      await check("document.activeElement.textContent.includes('3.2#1')")
      mkdirSync('build/slices', { recursive: true })
      for (const [width, height, theme] of [[600,800,'dark'], [1440,920,'light']]) {
        await viewport(wc, width, height)
        await js(`document.documentElement.dataset.theme='${theme}'`)
        await js("document.querySelector('.verify-step button').focus()")
        const top = await js("document.querySelector('.dialog-body').scrollTop")
        await enter('.verify-step button')
        await visible('复验依据')
        const item = expected.after.items[1]
        await enter('[data-item=TE-2] summary')
        await visible(item.reason)
        await visible(item.source_baseline)
        await visible(item.baseline)
        await check("document.querySelector('[data-item=TE-2] button.link')?.textContent.includes('receipt:4#1')")
        await js("document.querySelector('.verification').scrollIntoView()")
        await delay(150)
        assert.ok(await js("[document.documentElement,...document.querySelectorAll('.drawer,.dialog-body,.verification,.verify-sha')].every(n=>n.scrollWidth<=n.clientWidth)"))
        writeFileSync('build/slices/verification-' + theme + '.png', (await wc.capturePage()).toPNG())
        await enter('[data-item=TE-2] button.link')
        await check("document.activeElement.dataset.check === 'TE-2' && document.activeElement.closest('details[open]').dataset.record === 'receipt:4#1'")
        await click('.verification button', '返回进展')
        await check("document.activeElement.matches('.verify-step button')")
        assert.equal(await js("document.querySelector('.dialog-body').scrollTop"), top)
        console.log('TE-11/12:', width, height, theme, 'keyboard source, baseline, return, overflow OK')
      }
      await refresh('legacy')
      await click('.drawer-tabs button', '验收与合并')
      await visible('缺原实测依据 2 项')
      await click('.verification summary', 'TE-1')
      await visible('缺少有效清单或基线不符')
      await click('.verification button', 'receipt:4#1')
      await visible('总体验收通过')
      await refresh('expanded')
      await click('.drawer-tabs button', '验收与合并')
      await check("document.querySelector('[data-item=TE-2] summary')?.textContent.includes('扩验')")
      await refresh('multi')
      await visible('业务必验 0 · 可复用 2 · 改动检查 1')
      await click('.drawer-tabs button', '验收与合并')
      await visible('已复用')
      await click('.verification summary', 'CHANGE-1')
      await visible(expected.multi.items[0].baseline)
      await visible(expected.multi.change_checks[0].impact)
      await click('.drawer button', '查看 3.2#1 影响')
      await check("document.activeElement.parentElement.dataset.merge === '3.2#1'")
      await click('.verification button', 'receipt:4#2')
      await check("document.activeElement.parentElement.dataset.record === 'receipt:4#2'")
      console.log('TE-11: multi-repo, reused evidence and separate change check OK')
      await refresh('authorized')
      await click('.drawer-tabs button', '验收与合并')
      await visible('仅原单元尝试，不豁免单项')
      await click('.verification summary', '授权豁免')
      await visible('本轮限域放行')
      await refresh()
      await visible('业务必验 2')
      await click('.drawer button', '重新规划')
      assert.equal(await js("document.querySelector('.drawer textarea').value"), draft + ' ')
      for (const [name, error] of [['auth', '无权读取复验依据'], ['network', '请检查连接后刷新']]) {
        copyFileSync(join(root, name + '.json'), ledger)
        await click('.drawer button', '预估复验')
        await visible(error)
        assert.ok(await js("!document.body.innerText.includes('业务必验 2')"))
        await refresh()
        await visible('业务必验 2')
        await click('.drawer button', '重新规划')
      }
      await click('.drawer button', '预估复验')
      await close()
      await click('.search-results button', 'child #1')
      await click('.drawer-tabs button', '验收与合并')
      await visible('复验范围未知')
      await delay(850)
      assert.ok(await js("!document.body.innerText.includes('业务必验 0') && !document.body.innerText.includes('实际必验待定')"))
      if (process.env.OLD_SRC) {
        process.env.PYTHONPATH = process.env.OLD_SRC
        await refresh()
        await visible('当前引擎不支持复验核算')
        await click('.drawer button', '重新规划')
        assert.equal(await js("document.querySelector('.drawer textarea').value"), draft + ' ')
        await click('.drawer-tabs button', '验收与合并')
        await visible('receipt:4#1')
        console.log('TE-12: old engine preserved drafts and timeline')
      }
      assert.deepEqual(errors, [])
      console.log('TE-11/12: expansion, authorization, invalid plan, late replies, drift, same number, denied and offline OK')
      app.exit()
    } catch (error) { fail(error) }
  })
})
require('../build/app/main.cjs')
