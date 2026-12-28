const { app } = require('electron')
const { readFileSync, copyFileSync, writeFileSync } = require('node:fs')
const { join } = require('node:path')
const assert = require('node:assert/strict')
const { setTimeout: delay } = require('node:timers/promises')

app.setPath('userData', join(process.argv[2], 'profile'))
app.once('browser-window-created', (_, win) => {
  const wc = win.webContents
  const original = readFileSync(process.env.LOOP_STORE)
  const errors = [], external = []
  wc.on('console-message', ({ level, message }) => {
    if (level === 'error') errors.push(message.slice(0, 100))
  })
  wc.session.webRequest.onCompleted(({ url }) => {
    if (/^https?:/.test(url)) external.push(url)
  })
  const js = expr => wc.executeJavaScript(expr)
  async function check(expr) {
    for (let n = 0; n < 160; n++) {
      if (await js(expr)) return
      await delay(50)
    }
    throw Error(expr + ' ' + JSON.stringify(errors) + ' ' + await js('document.body.innerText.slice(-400)'))
  }
  const click = async (selector, label = '') => {
    const button = `[...document.querySelectorAll('${selector}')].find(el => el.textContent.includes('${label}'))`
    await check('!!' + button)
    await js(button + '.focus()')
    await js(button + '.click()')
    await delay(50)
  }
  const type = async (selector, value) => {
    await check(`!!document.querySelector('${selector}')`)
    await js(`(() => {
      const input = document.querySelector('${selector}')
      input.value = '${value}'
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })()`)
    await delay(50)
  }
  const close = async () => {
    await js("Array.from(document.querySelectorAll('dialog[open]')).at(-1).requestClose()")
    await delay(80)
  }
  wc.once('did-finish-load', async () => {
    try {
      await click('.finder')
      assert.equal(await js("window.loop.issue(1, 'sample/project-0#5')"), null)
      assert.equal(await js("window.loop.issue(1, '../other#1')"), null)
      await type('.searchbox input', '首开唯一词')
      await check("document.querySelector('.body-search')?.innerText.includes('无权读取 · sample/project-1#2')")
      await click('.search-results button', '首开唯一词')
      await check("document.querySelector('mark.found')?.textContent === '首开唯一词'")
      await check("document.querySelector('.design-text').innerText.includes('已核对版本')")
      await click('.open-reader')
      await click('.reading-focus [aria-label=原文]')
      await check("document.querySelector('.reading-focus pre') && document.querySelector('.reading-focus').innerText.includes('<script>')")
      await close()
      await check("document.activeElement.matches('.open-reader')")
      await click('.drawer button', '工程配置')
      await click('.context-back')
      await check("document.querySelector('mark.found')?.textContent === '首开唯一词'")
      await check("document.activeElement.textContent.includes('工程配置')")
      await close()
      await check("document.querySelector('.searchbox input')?.value === '首开唯一词'")
      await type('.searchbox input', 'project-1 #1 原文')
      await click('.search-results button', 'project-1 #1')
      await check("document.querySelector('.read-pages')?.innerText.includes('另一仓的初稿')")
      await close()
      await close()
      await check("document.activeElement.matches('.finder')")
      console.log('TE-13/14/30: verified design, initial text, scoped search and nested return OK')
      await click('.navrow[aria-label=待我处理]')
      await check("document.querySelector('.need-detail')?.innerText.includes('是否按原方案继续')")
      await click('.choice', '补充')
      await type('.need-detail textarea', '只起草不发送')
      await click('.need-detail button', '生成回复草稿')
      await click('.issue-cross button', '核对需求设计')
      await check("!!document.querySelector('.read-pages')")
      await close()
      await check("document.querySelector('.need-detail textarea').value === '只起草不发送'")
      await click('.need-detail button', '查看提问依据')
      await click('.evidence-log summary', 'ask:')
      await check("document.querySelector('.evidence-log').innerText.includes('<img src=')")
      await close()
      assert.deepEqual(readFileSync(process.env.LOOP_STORE), original)
      copyFileSync(join(process.argv[2], 'replacement.json'), process.env.LOOP_STORE)
      await click('[aria-label=刷新本机状态]')
      await check("document.querySelector('.need-detail')?.innerText.includes('请核对调整后的方案')")
      await check("document.querySelector('.inbox-page')?.innerText.includes('草稿已失效')")
      assert.equal(await js("document.querySelector('.need-detail textarea').value"), '')
      assert.ok(await js("!document.querySelector('.choice.chosen')"))
      await click('[aria-label=新建需求]')
      await type('#draft-name', '仅本窗口草稿')
      await click('dialog footer .primary')
      await check("document.activeElement.matches('select[aria-label=主仓]')")
      await js("const repo = document.activeElement; repo.selectedIndex = 1; repo.dispatchEvent(new Event('change',{bubbles:true}))")
      await click('dialog footer .primary')
      await check("document.body.innerText.includes('仅本窗口草稿')")
      assert.ok(await js("!window.executed && !document.querySelector('img,script:not([src])') && !localStorage.length"))
      await js("window.confirm = () => { window.confirmed = true; return true }; void 0")
      const config = process.env.LOOP_CONFIG
      writeFileSync(config, JSON.stringify({ ...JSON.parse(readFileSync(config)), owner: 'another' }))
      await click('[aria-label=刷新本机状态]')
      await check("window.confirmed && !document.body.innerText.includes('仅本窗口草稿')")
      assert.equal(await js("window.loop.issue(2, 'sample/project-0#1')"), null)
      assert.deepEqual(external, [])
      assert.deepEqual(errors, [])
      console.log('TE-15/16/32: question, evidence, unsent reply, required repo, inert content and zero external requests OK')
      app.exit()
    } catch (error) {
      console.error(error)
      app.exit(1)
    }
  })
})
require('../build/app/main.cjs')
