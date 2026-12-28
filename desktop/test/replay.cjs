const { app, BrowserWindow, nativeImage } = require('electron')
const { readFileSync, writeFileSync, mkdirSync } = require('node:fs')
const { resolve, join } = require('node:path')
const assert = require('node:assert/strict')
const { setTimeout: delay } = require('node:timers/promises')
const { createHash } = require('node:crypto')

const output = resolve('build/screens')
const pack = process.argv[2]
const requested = process.argv.slice(3)
const entries = require('./screens.json')
app.commandLine.appendSwitch('force-device-scale-factor', '2')
app.commandLine.appendSwitch('force-prefers-reduced-motion')
app.setPath('userData', resolve('build/runner-profile'))
app.on('window-all-closed', () => {})
app.whenReady().then(async () => {
  mkdirSync(output, { recursive: true })
  const rows = []
  for (const [id, name, area, route, hash] of entries) {
    if (requested.length && !requested.includes(id)) continue
    const win = new BrowserWindow({
      show: false, width: 1440, height: 920, useContentSize: true, enableLargerThanScreen: true,
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false, backgroundThrottling: false, partition: 'replay' },
    })
    const wc = win.webContents
    const errors = []
    wc.on('console-message', (detail) => {
      if (detail.level === 'error') errors.push(detail.message.slice(0, 150))
    })
    wc.setWindowOpenHandler(() => ({ action: 'deny' }))
    const js = code => wc.executeJavaScript(code)
    const spec = area === '设计规范'
    const path = resolve('build', spec ? 'spec' : 'replay', 'index.html')
    await win.loadFile(resolve('build/replay/index.html'))
    const windows = ['34','35'].includes(id)
    await js(`localStorage.clear()
      localStorage.setItem('ll-ux-os', '${windows ? 'windows' : 'mac'}')
      if (${windows}) {
        localStorage.setItem('ll-ux-theme', 'dark')
        localStorage.setItem('ll-ux-density', 'compact')
      }`)
    await win.loadURL('about:blank')
    await win.loadFile(path, { hash: route })
    try {
      wc.debugger.attach()
      await wc.debugger.sendCommand('Emulation.setFocusEmulationEnabled', { enabled: true })
      const firstClick = { '09': '进展详情', '14': '调整模型', '21': '工程差异', '27': '查看上次以来的变化' }[id]
      if (firstClick) {
        const point = await js(`(${center})(${JSON.stringify(firstClick)})`)
        for (const type of ['mousePressed', 'mouseReleased']) {
          await wc.debugger.sendCommand('Input.dispatchMouseEvent', { type, ...point, button: 'left', clickCount: 1 })
        }
        await wc.debugger.sendCommand('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 0, y: 0 })
      }
      await js(`(${operate})(${JSON.stringify(id)})`)
      await js('document.fonts.ready.then(() => true)')
      await delay(220)
      const heading = await js("document.querySelector('h1')?.innerText")
      if (route.startsWith('lookup/')) {
        assert.equal(await js("document.querySelector('.searchbox input')?.value"),
          id === '26' ? '有哪些需求还没做' : '巡检间隔')
      } else assert.ok(spec ? heading : heading === area, id + ' ' + heading + ' / ' + area)
      assert.equal(await js('innerWidth + "x" + innerHeight + "@" + devicePixelRatio'), '1440x920@2')
      assert.deepEqual(errors.splice(0), [])
      const png = (await wc.capturePage()).toPNG()
      const candidate = nativeImage.createFromBuffer(png)
      const bytes = readFileSync(join(pack, 'Lite-Loop/预览', id + '-' + name + '.png'))
      assert.equal(createHash('sha256').update(bytes).digest('hex'), hash)
      const actual = candidate.toBitmap()
      const expected = nativeImage.createFromBuffer(bytes).toBitmap()
      assert.equal(actual.length, 2880 * 1840 * 4)
      assert.equal(actual.length, expected.length)
      let count = 0, max = 0, sum = 0
      for (let i = 0; i < actual.length; i += 4) {
        if (actual.readUInt32LE(i) === expected.readUInt32LE(i)) continue
        count++
        for (let j = i; j < i + 3; j++) {
          const delta = Math.abs(actual[j] - expected[j])
          max = Math.max(max, delta)
          sum += delta
        }
      }
      writeFileSync(join(output, id + '.png'), png)
      rows.push([id, name, area, route, count, max, sum])
      console.log(id, name, count, max, sum)
    } catch (error) {
      console.error(id, error.message.slice(0, 220), errors.splice(0), await js('document.body.innerText.slice(0,120)'))
    } finally {
      win.destroy()
    }
  }
  if (!requested.length) {
    assert.equal(rows.length, 48)
    writeFileSync(join(output, 'diff.csv'), '图号,名称,区域,入口,不同像素数,单通道最大差,RGB绝对差总和\n' + rows.map(r => r.join(',')).join('\n') + '\n')
  } else assert.equal(rows.length, requested.length)
  app.quit()
}).catch(error => { console.error(error); app.exit(1) })

function center(label) {
  const button = Array.from(document.querySelectorAll('button')).find(b => b.getClientRects().length &&
    (b.getAttribute('aria-label') === label || b.innerText.trim().startsWith(label)))
  button.scrollIntoView({ block: 'nearest' })
  const rect = button.getBoundingClientRect()
  return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 }
}

async function operate(id) {
  const settle = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
  const click = async (label, root = document) => {
    const buttons = Array.from(root.querySelectorAll('button')).filter(b => b.getClientRects().length)
    const control = buttons.find(b => b.getAttribute('aria-label') === label || b.innerText.trim() === label)
      || buttons.find(b => b.innerText.includes(label))
    if (!control || control.disabled) throw Error('Missing ' + label + ' ' + buttons.slice(-10).map(b => b.innerText))
    control.click()
    await settle()
  }
  const fill = async (selector, value) => {
    const field = document.querySelector(selector)
    field.focus()
    field.value = value
    field.dispatchEvent(new Event('input', { bubbles: true }))
    await settle()
  }
  await settle()
  switch (id) {
    case '34': document.querySelector('[aria-label="外观与快捷键"]').focus(); break
    case '06':
      await click('专注阅读')
      await fill('.reading-focus input[aria-label="查找正文"]', '原句')
      break
    case '08': await click('待我处理'); break
    case '09': await click('验收与合并'); break
    case '12': await click('按模型'); break
    case '14':
      await click('上移候选 2')
      await fill('[aria-label="候选 1 的用途"]', '优先处理跨模块改动，先检查相邻工程的约束。')
      await click('预览变更', document.querySelector('dialog'))
      break
    case '19': await click('xxnBot-v2', document.querySelector('.canvas')); break
    case '20': await click('工程差异'); break
    case '21': {
      document.querySelector('.cmp-value[aria-label^="xxn-lite-loop 每单元审稿上限"]').click()
      await settle()
      await click('固定当前值')
      await click('我的个人默认')
      await fill('dialog input[type=number]', '4')
      await click('预览两层变更')
      break
    }
    case '22': await click('原文', document.querySelector('.lib-content')); break
    case '23': await click('合并阅读'); break
    case '27': if (!document.querySelector('dialog[open]')) throw Error('Missing digest')
  }
}
