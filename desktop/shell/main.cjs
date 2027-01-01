const { app, dialog, ipcMain, Menu } = require('electron')
const { basename, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createWindow } = require('./window.cjs')
const { verification, applyConfig, previewConfig, readConfig, readRetro, readIssue, readStatus, filename, preview } = require('./status.cjs')

app.whenReady().then(() => {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(process.platform === 'darwin' ? [{ role: 'appMenu' }] : []),
    { role: 'editMenu' }, { role: 'windowMenu' },
  ]))
  const win = createWindow(__dirname)
  const page = join(__dirname, 'index.html')
  let selected
  let scan, previewFile, picking = false
  let generation = 0, reader, candidate, configReader
  const pending = new Map()
  function cancelReads() {
    reader = null
    configReader = null
    for (const job of pending.values()) job.abort()
    pending.clear()
  }
  function handle(channel, action, count = 0) {
    ipcMain.handle(channel, async (event, ...args) => {
      if (args.length !== count || win.isDestroyed() || event.sender !== win.webContents ||
          event.senderFrame !== win.webContents.mainFrame || event.senderFrame.url !== pathToFileURL(page).href) {
        throw new Error('Invalid request')
      }
      return action(...args)
    })
  }
  async function load(file, history = false) {
    scan?.abort()
    const current = scan = new AbortController()
    const result = await readStatus(file, history, current.signal)
    if (!result || current !== scan) return null
    const { previewFile: executable, issueFile, configFile, canRead, ...reply } = result
    const scanId = ++generation
    candidate = { scanId, executable }
    if (configFile) {
      reply.data.configId = scanId
      candidate.configReader = { file: configFile, data: reply.data }
    }
    if (issueFile && reply.data?.identity) {
      const { data } = reply
      const allowed = new Set(data.repos.filter(p => p.coverage === 'complete').map(p => p.id))
      const issues = data.status.issues.filter(i => allowed.has(i.repo))
      if (canRead) data.readerId = scanId
      if (data.canRetro) data.retroId = scanId
      candidate.reader = { file: issueFile, data, rows: new Map(issues.map(i => [i.issue, i])) }
    }
    return { ...reply, scanId, canPreview: !!executable }
  }
  handle('loop:finishScan', (id, accepted) => {
    if (!candidate || candidate.scanId !== id) return
    if (accepted === true) {
      cancelReads()
      reader = candidate.reader
      configReader = candidate.configReader
      previewFile = candidate.executable
    }
    candidate = null
  }, 2)
  win.on('closed', () => {
    cancelReads()
    scan?.abort()
  })
  handle('loop:configApply', async (id, token) => {
    const current = configReader
    if (!current?.plan || id !== current.data.configId || token !== current.plan.preview_id) return null
    const request = current.plan
    current.plan = null
    try {
      return await applyConfig(current.file, current.data, request)
    } catch {
      return null
    }
  }, 2)
  async function readLocal(key, current, read) {
    if (pending.has(key)) return null
    const job = new AbortController()
    pending.set(key, job)
    try {
      const result = await read(current.file, current.data, job.signal)
      return job.signal.aborted ? null : result
    } catch {
      return null
    } finally {
      if (pending.get(key) === job) pending.delete(key)
    }
  }
  handle('loop:config', id => configReader && id === configReader.data.configId
    ? readLocal('config', configReader, readConfig) : null, 1)
  handle('loop:retro', id => reader && Number.isInteger(id) && id === reader.data.retroId
    ? readLocal('retro', reader, readRetro) : null, 1)
  handle('loop:configPreview', async (id, edits) => {
    if (!configReader?.data.canTrial || id !== configReader.data.configId || !Array.isArray(edits)) return null
    const current = configReader
    current.plan = null
    pending.get('trial')?.abort()
    const job = new AbortController()
    pending.set('trial', job)
    try {
      const result = await previewConfig(current.file, current.data, edits, job.signal)
      if (!job.signal.aborted && current.data.canApply && typeof result.token === 'string')
        current.plan = { preview_id: result.token, edits }
      return job.signal.aborted ? null : result
    } catch {
      return null
    } finally {
      if (pending.get('trial') === job) pending.delete('trial')
    }
  }, 2)
  handle('loop:verification', (id, ref, plan) => {
    const row = reader?.data.canVerify && id === reader.data.readerId && reader.rows.get(ref)
    if (!row || (plan !== null && typeof plan !== 'string')) return null
    const key = 'verification:' + ref
    pending.get(key)?.abort()
    pending.delete(key)
    return readLocal(key, reader, (file, data, signal) => verification(file, data, row, plan, signal))
  }, 3)
  handle('loop:issue', async (id, ref) => {
    const row = reader && Number.isInteger(id) && id === reader.data.readerId && reader.rows.get(ref)
    if (!row || pending.has(ref)) return null
    const job = new AbortController()
    pending.set(ref, job)
    try {
      const result = await readIssue(reader.file, reader.data, row, job.signal)
      return job.signal.aborted ? null : result
    } catch {
      return job.signal.aborted ? null : { state: 'unavailable' }
    } finally {
      if (pending.get(ref) === job) pending.delete(ref)
    }
  }, 2)
  handle('loop:cancelIssue', (id, ref) => {
    if (id !== reader?.data.readerId) return
    pending.get(ref)?.abort()
    pending.delete(ref)
  }, 2)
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
