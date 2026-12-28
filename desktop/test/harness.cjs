const { app } = require('electron')
const assert = require('node:assert/strict')

if (process.env.DESKTOP_TEST_SMALL_SCREEN === '1') {
  app.on('browser-window-created', (_, win) => {
    const [width, height] = win.getSize()
    win.setMaximumSize(1008, 720)
    win.setSize(Math.min(width, 1008), Math.min(height, 720))
    const check = () => {
      const [w, h] = win.getSize()
      assert.ok(w <= 1008 && h <= 720, 'Physical window escaped limit: ' + [w, h])
    }
    check()
    win.on('resize', check)
    console.log('Limited window', win.getSize())
  })
}
