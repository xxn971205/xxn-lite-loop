require('./harness.cjs')
const { app, BrowserWindow } = require('electron')
const assert = require('node:assert/strict')
const { resolve } = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')

app.commandLine.appendSwitch('force-prefers-reduced-motion')
app.setPath('userData', resolve('build/interaction-profile'))
app.whenReady().then(async () => {
  const win = new BrowserWindow({
    show: false, width: 1440, height: 920, useContentSize: true, enableLargerThanScreen: true,
    webPreferences: { partition: 'interaction', backgroundThrottling: false },
  })
  const wc = win.webContents
  const js = code => wc.executeJavaScript(code)
  async function visit(hash) {
    await win.loadURL('about:blank')
    await win.loadFile(resolve('build/replay/index.html'), { hash })
    await delay(120)
  }
  await visit('home')
  await js(`(${keyboard})()`)
  await visit('issues/design/482')
  await js(`(${reading})()`)
  console.log('P01 P02 keyboard, composition, search, reading, focus OK')
  await js("Array.from(document.querySelectorAll('.drawer-tabs button')).find(b => b.textContent === '进展').click()")
  await delay(80)
  assert.equal(await js("document.querySelectorAll('.timeline .done').length"), 3)
  assert.ok(await js("document.querySelector('.timeline .here').textContent.includes('环境验证')"))
  await visit('scene/partial')
  await js("document.querySelector('.navrow[aria-label=待我处理]').click()")
  await delay(80)
  assert.equal(await js("document.querySelector('.need-detail h3').textContent"), '主干合并冲突')
  assert.equal(await js("document.querySelectorAll('.need-detail textarea').length"), 1)
  console.log('D02 D05: three completed stages, current verification, conflict before merge OK')
  await visit('scene/planned')
  assert.ok(await js("document.body.innerText.includes('未开工 8')"))
  await visit('home')
  assert.ok(await js("['待我处理', '未开工 8','15'].every(t => document.body.innerText.includes(t))"))
  await js("document.querySelector('.navrow[aria-label=配置中心]').click()")
  await delay(80)
  assert.ok(await js("document.body.innerText.includes('我的默认设置')"))
  console.log('P06 planned and daily, configuration overview OK')
  const widths = [336, ...[720, 1020, 1130, 1290, 1550].flatMap(n => [n-1,n,n+1]), 1580]
  for (const [theme, density] of [['light', 'normal'], ['dark', 'compact'], ['dark', 'normal'], ['light', 'compact']]) {
    await js(`localStorage.setItem('ll-ux-theme','${theme}');localStorage.setItem('ll-ux-density','${density}')`)
    for (const route of ['settings/roles', 'settings/model-preview', 'settings/tracks', 'inbox']) {
      await visit(route)
      for (const width of widths) {
        win.setContentSize(width, 820)
        await delay(70)
        const state = await js(`(() => {
          const html = document.documentElement
          const main = document.querySelector('main')
          const button = document.querySelector('dialog footer button.primary') || document.querySelector('.finder')
          return [innerWidth, html.dataset.theme, html.dataset.density,
            html.scrollWidth - innerWidth, main.scrollWidth - main.clientWidth,
            getComputedStyle(button).transitionDuration, !!button.getAttribute('aria-label') || !!button.textContent]
        })()`)
        assert.deepEqual(state, [width, theme, density, 0, 0, '0s', true], route + ' ' + width + ' ' + state)
      }
    }
  }
  console.log('P03 P04 17 widths, four appearances, roles, model dialog, tracks and inbox OK')
  win.setContentSize(1440, 920)
  await visit('retro/friction')
  await js(`(${notes})()`)
  const second = new BrowserWindow({ show: false, webPreferences: { partition: 'interaction', backgroundThrottling: false } })
  await second.loadFile(resolve('build/replay/index.html'), { hash: 'retro/friction' })
  await delay(120)
  assert.ok(await second.webContents.executeJavaScript("!!document.querySelector('h1') && !document.body.innerText.includes('独立窗口标记')"))
  second.destroy()
  assert.ok(await js("document.body.innerText.includes('独立窗口标记')"))
  console.log('TE-16 L04: global and issue notes, linked draft, discard prompt and window isolation OK')
  app.exit()
}).catch(error => { console.error(error); app.exit(1) })

async function keyboard() {
  const wait = () => new Promise(resolve => setTimeout(resolve, 60))
  const key = (target, key, props) => target.dispatchEvent(new KeyboardEvent('keydown', {
    key, bubbles: true, cancelable: true, ...props,
  }))
  const finder = document.querySelector('.finder')
  finder.focus()
  for (const props of [{ isComposing: true }, { keyCode: 229 }]) {
    key(finder, '/', props)
    key(finder, 'k', { ...props, metaKey: true })
    await wait()
    if (document.querySelector('dialog')) throw Error('Search opened during composition')
  }
  for (const mod of ['metaKey','ctrlKey']) {
    key(finder, 'k', { [mod]: true })
    await wait()
    const input = document.querySelector('.searchbox input')
    if (!input || input !== document.activeElement) throw Error('Missing search focus')
    input.value = '未开工'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    await wait()
    const at = () => input.getAttribute('aria-activedescendant')
    const start = at()
    key(input, 'ArrowDown', { isComposing: true })
    key(input, 'Enter', { keyCode: 229 })
    await wait()
    if (!input.isConnected || !start || at() !== start) throw Error('Composition moved selection')
    input.closest('dialog').requestClose()
    await wait()
    if (document.activeElement !== finder) throw Error('Focus did not return to search')
  }
}

async function reading() {
  const wait = () => new Promise(resolve => setTimeout(resolve, 90))
  document.querySelector('.open-reader').click()
  await wait()
  const dialog = document.querySelector('.reading-focus')
  const input = dialog.querySelector('input')
  const size = dialog.querySelector('[aria-label=中]')
  const key = (target, key, props) => target.dispatchEvent(new KeyboardEvent('keydown', {
    key, bubbles: true, cancelable: true, ...props,
  }))
  size.focus()
  for (const props of [{ isComposing: true }, { keyCode: 229 }]) {
    key(size, 'ArrowRight', props)
    key(size, 'f', { ...props, ctrlKey: true })
    await wait()
    if (document.activeElement !== size || size.getAttribute('aria-pressed') !== 'true') throw Error('IME')
  }
  key(size, 'ArrowRight')
  await wait()
  if (dialog.querySelector('[aria-label=大]').getAttribute('aria-pressed') !== 'true') throw Error('Size')
  key(size, 'f', { metaKey: true })
  if (document.activeElement !== input) throw Error('Focus')
  input.value = '原句'
  input.dispatchEvent(new Event('input', { bubbles: true }))
  const count = () => dialog.querySelector('.inside-find [aria-live]').textContent
  await wait()
  for (const [props, expected] of [[{keyCode:229}, '1/7'], [{isComposing:true}, '1/7'], [{}, '2/7'], [{shiftKey:true}, '1/7']]) {
    key(input, 'Enter', props)
    await wait()
    if (count() !== expected) throw Error('Expected ' + expected + ', got ' + count())
  }
  dialog.querySelector('[aria-label=原文]').click()
  await wait()
  if (input.value !== '原句') throw Error('Lost query')
  dialog.requestClose()
  await wait()
  if (!document.querySelector('.drawer[open]') || document.querySelector('.reading-focus')) throw Error('Layers')
  if (!document.activeElement.matches('.open-reader')) throw Error('Focus restore')
}

async function notes() {
  const wait = () => new Promise(resolve => setTimeout(resolve, 65))
  async function click(selector, label = '') {
    const button = Array.from(document.querySelectorAll(selector)).find(b => b.textContent.includes(label))
    if (!button) throw Error(selector + label)
    button.click()
    await wait()
  }
  async function set(selector, value) {
    const el = document.querySelector(selector)
    el.value = value
    el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
    await wait()
  }
  for (const kind of ['全局', '需求']) {
    await click('[aria-label=记录摩擦]')
    await set('dialog textarea', '独立窗口标记' + kind)
    if (kind === '需求') {
      await click('[aria-label=记录归属] button', '需求')
      await set('[aria-label=筛选关联需求]', '#68')
      const option = document.querySelector('[aria-label=关联需求] option:nth-child(2)')
      await set('[aria-label=关联需求]', option.value)
    }
    await click('dialog .primary')
  }
  await set('[aria-label=标记便签]', '拟转单')
  await click('button', '起草改进需求')
  if (!document.querySelector('[aria-label=主仓]')?.value) throw Error('No primary repository')
  await click('dialog footer .primary')
  await click('.context-back')
  await click('[aria-label=删除此草稿]')
  if (!document.body.innerText.includes('确认删除')) throw Error('Missing discard question')
  await click('.projects-nav button')
  if (document.body.innerText.includes('独立窗口标记全局')) throw Error('Unbound note in repository')
  await click('.projects-nav button')
  if (!document.body.innerText.includes('独立窗口标记全局')) throw Error('Lost unbound note')
}
