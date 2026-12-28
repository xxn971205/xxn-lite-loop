const { app, dialog, ipcMain, Menu } = require('electron')
const { basename, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createWindow } = require('./window.cjs')
const { readStatus, filename } = require('./status.cjs')

app.whenReady().then(() => {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(process.platform === 'darwin' ? [{ role: 'appMenu' }] : []),
    { role: 'editMenu' }, { role: 'windowMenu' },
  ]))
  const win = createWindow(__dirname)
  const page = join(__dirname, 'index.html')
  let selected
  let busy = false
  function handle(channel, action) {
    ipcMain.handle(channel, async (event, ...args) => {
      if (busy || args.length || win.isDestroyed() || event.sender !== win.webContents ||
          event.senderFrame !== win.webContents.mainFrame || event.senderFrame.url !== pathToFileURL(page).href) {
        throw new Error('Invalid request')
      }
      busy = true
      try {
        return await action()
      } finally {
        busy = false
      }
    })
  }
  handle('loop:status', () => readStatus(selected))
  handle('loop:select', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(win, {
      title: '选择可信的本机 ' + filename, properties: ['openFile', 'showHiddenFiles'],
    })
    if (canceled) return null
    const [file] = filePaths
    if (basename(file).toLowerCase() !== filename) {
      return { state: 'unavailable', reason: '请选择 ' + filename, paths: [] }
    }
    const result = await readStatus(file)
    if (result.state === 'ready') selected = file
    return result
  })
  win.webContents.on('will-prevent-unload', event => {
    const answer = dialog.showMessageBoxSync(win, {
      type: 'question', message: '关闭后将丢失本窗口的草稿和便签。',
      buttons: ['继续编辑', '放弃并关闭'], defaultId: 0, cancelId: 0,
    })
    if (answer === 1) event.preventDefault()
  })
  win.loadFile(page)
})
app.on('window-all-closed', () => app.quit())
