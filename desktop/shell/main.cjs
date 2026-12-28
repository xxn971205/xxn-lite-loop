const { app, dialog, ipcMain, Menu } = require('electron')
const { basename, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createWindow } = require('./window.cjs')
const { readStatus, filename, preview } = require('./status.cjs')

app.whenReady().then(() => {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(process.platform === 'darwin' ? [{ role: 'appMenu' }] : []),
    { role: 'editMenu' }, { role: 'windowMenu' },
  ]))
  const win = createWindow(__dirname)
  const page = join(__dirname, 'index.html')
  let selected
  let scan, previewFile, picking = false
  function handle(channel, action) {
    ipcMain.handle(channel, async (event, ...args) => {
      if (args.length || win.isDestroyed() || event.sender !== win.webContents ||
          event.senderFrame !== win.webContents.mainFrame || event.senderFrame.url !== pathToFileURL(page).href) {
        throw new Error('Invalid request')
      }
      return action()
    })
  }
  async function load(file, history = false) {
    scan?.abort()
    const current = scan = new AbortController()
    const result = await readStatus(file, history, current.signal)
    if (!result || current !== scan) return null
    const { previewFile: executable, ...reply } = result
    previewFile = executable
    return { ...reply, canPreview: !!executable }
  }
  win.on('closed', () => scan?.abort())
  handle('loop:status', () => load(selected))
  handle('loop:history', () => load(selected, true))
  handle('loop:preview', async () => {
    if (!previewFile || picking) return null
    const file = previewFile
    picking = true
    try {
      const { canceled, filePaths } = await dialog.showOpenDialog(win, {
        title: '选择要预览的工程主检出', properties: ['openDirectory'],
      })
      if (canceled || file !== previewFile) return null
      return await preview(file, filePaths[0])
    } catch {
      return { error: '预览失败，请核对主检出、远端地址和登记信息。' }
    } finally {
      picking = false
    }
  })
  handle('loop:select', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(win, {
      title: '选择可信的本机 ' + filename, properties: ['openFile', 'showHiddenFiles'],
    })
    if (canceled) return null
    const [file] = filePaths
    if (basename(file).toLowerCase() !== filename) {
      return { state: 'unavailable', reason: '请选择 ' + filename, paths: [] }
    }
    const result = await load(file)
    if (result?.state === 'ready' || result?.canPreview) selected = file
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
