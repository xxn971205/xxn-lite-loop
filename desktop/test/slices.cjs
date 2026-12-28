const { viewport } = require('./harness.cjs')
const assert = require('node:assert/strict')
const { mkdirSync, writeFileSync } = require('node:fs')
const { setTimeout: delay } = require('node:timers/promises')

module.exports = async function capture(win, id, selector, labels) {
  const wc = win.webContents
  const js = code => wc.executeJavaScript(code)
  const theme = await js('document.documentElement.dataset.theme')
  const folder = 'build/slices'
  mkdirSync(folder, { recursive: true })
  try {
    await viewport(wc, id === '01' ? 1280 : 728, 820)
    for (const mode of ['light', 'dark']) {
      await js(`document.documentElement.dataset.theme = '${mode}'`)
      await delay(180)
      const { rect, text, overflow, buttons } = await js(`(() => {
        const el = document.querySelector('${selector}')
        const box = el.getBoundingClientRect()
        const y = Math.max(0, Math.floor(box.top))
        const controls = [...el.querySelectorAll('button')].filter(b => b.getClientRects().length)
        return { rect: {x: 0, y, width: innerWidth, height: Math.ceil(Math.min(innerHeight, box.bottom)) - y},
          text: el.innerText, overflow: [document.documentElement, el].map(n => n.scrollWidth - n.clientWidth),
          buttons: controls.map(b => b.getAttribute('aria-label') || b.textContent) }
      })()`)
      assert.deepEqual(overflow, [0, 0], id + ' horizontal overflow ' + overflow)
      assert.ok(buttons.length && buttons.every(Boolean), id + ' unnamed button')
      for (const label of labels) assert.ok(text.includes(label) || buttons.includes(label), id + ' ' + label)
      const png = (await wc.capturePage(rect)).toPNG()
      assert.ok(png.length > 0)
      writeFileSync(folder + '/' + id + '-' + mode + '.png', png)
    }
    console.log('TE-4', id, 'light/dark OK')
  } finally {
    await js(`document.documentElement.dataset.theme = ${JSON.stringify(theme)} || 'light'`)
    if (wc.debugger.isAttached()) wc.debugger.detach()
    await delay(120)
  }
}
