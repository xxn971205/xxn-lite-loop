const { fail } = require('./harness.cjs')
const { app, BrowserWindow, WebContentsView } = require('electron')
const assert = require('node:assert/strict')
const { resolve } = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')

app.setPath('userData', resolve('build/navigation-profile'))
app.whenReady().then(async () => {
  const win = new BrowserWindow({ show: false })
  const view = new WebContentsView({
    webPreferences: { partition: 'navigation', backgroundThrottling: false },
  })
  win.contentView.addChildView(view)
  const wc = view.webContents
  const js = code => wc.executeJavaScript(code)
  const expectWidth = async expected => {
    const deadline = performance.now() + 3000
    let width = await js('innerWidth')
    while (width !== expected && performance.now() < deadline) {
      await delay(25)
      width = await js('innerWidth')
    }
    assert.equal(width, expected, `zoom ${wc.getZoomFactor()}, CSS width ${width}, expected ${expected}`)
    console.log('Renderer zoom', wc.getZoomFactor(), 'CSS width', width)
  }
  view.setBounds({ x: 0, y: 0, width: 600, height: 800 })
  await wc.loadFile(resolve('build/replay/index.html'), { hash: 'home' })
  assert.deepEqual(await js('[innerWidth, innerHeight]'), [600, 800])
  wc.debugger.attach()
  const send = (name, params) => wc.debugger.sendCommand(name, params)
  await send('Emulation.setFocusEmulationEnabled', { enabled: true })
  const focused = () => js('document.activeElement.getAttribute("aria-label") || document.activeElement.tagName')
  const press = async (key, keyCode) => {
    for (const type of ['rawKeyDown', 'keyUp'])
      await send('Input.dispatchKeyEvent', { type, key, code: key, windowsVirtualKeyCode: keyCode })
    await delay(80)
  }
  const click = async selector => {
    await js(`{ const b = document.querySelector('${selector}'); b.focus(); b.click() }`)
    await delay(80)
  }
  const pages = ['工作台', '待我处理', '需求池', '运行与巡检', '复盘中心', '配置中心', '工程管理', '工具与帮助']
  const routes = await js("Array.from(document.querySelectorAll('.side .navrow'), b => b.getAttribute('aria-label'))")
  const check = list => pages.forEach(page => assert.ok(list.includes(page), 'Missing page: ' + page))
  assert.throws(() => check(routes.filter(page => page !== '需求池')), /Missing page: 需求池/)
  check(routes)
  await click('.expand-btn')
  assert.equal(await focused(), '收起导航')
  await press('Escape', 27)
  assert.equal(await focused(), '展开导航')
  await click('.expand-btn')
  await click('.finder')
  assert.ok(await js('document.activeElement.matches(".searchbox input")'))
  await press('Escape', 27)
  assert.equal(await focused(), '展开导航')
  await click('.expand-btn')
  await click('.navrow[aria-label=需求池]')
  assert.equal(await focused(), 'H1')
  assert.equal(await js("document.activeElement.textContent"), '需求池')
  view.setBounds({ x: 0, y: 0, width: 1440, height: 920 })
  await expectWidth(1440)
  assert.equal(await js('innerHeight'), 920)
  await click('.collapse-btn')
  assert.equal(await focused(), '展开导航')
  await click('.expand-btn')
  assert.equal(await focused(), '收起导航')
  await click('.finder')
  await js(`{ const input = document.activeElement; input.value = '未开工'
    input.dispatchEvent(new Event('input', { bubbles: true })) }`)
  await delay(100)
  await press('ArrowDown', 40)
  await press('ArrowUp', 38)
  await press('Enter', 13)
  assert.equal(await js("document.querySelectorAll('.issue-line').length"), 8)
  assert.equal(await focused(), 'H1')
  console.log('P01 navigation, search, arrows, Enter and Escape focus OK')
  await send('Emulation.setEmulatedMedia', { features: [
    { name: 'forced-colors', value: 'active' }, { name: 'prefers-reduced-motion', value: 'reduce' },
  ] })
  for (const factor of [1.25, 1.5]) {
    wc.setZoomFactor(factor)
    await expectWidth(1440 / factor)
    await click('.finder')
    await press('Tab', 9)
    assert.deepEqual(await js(`[matchMedia('(forced-colors: active)').matches,
      document.documentElement.scrollWidth - innerWidth, getComputedStyle(document.activeElement).outlineStyle,
      getComputedStyle(document.activeElement).transitionDuration]`), [true, 0, 'dashed', '0s'])
    await press('Escape', 27)
    assert.equal(await focused(), '全局搜索')
  }
  console.log('P03 P04 renderer zoom 125/150%, forced colors, reduced motion and keyboard focus OK')
  app.exit()
}).catch(fail)
