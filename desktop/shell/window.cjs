const { BrowserWindow, session } = require('electron')
const { existsSync } = require('node:fs')
const { join } = require('node:path')
const { pathToFileURL } = require('node:url')

function createWindow(root, options = {}) {
  const allowed = new Set(['index.html', 'app.css', 'app.js'].map(file => pathToFileURL(join(root, file)).href))
  const local = session.fromPartition('workbench')
  local.webRequest.onBeforeRequest(({ url }, reply) => {
    reply({ cancel: !allowed.has(url.split('#')[0]) })
  })
  local.setPermissionRequestHandler((_contents, _permission, reply) => reply(false))
  local.setPermissionCheckHandler(() => false)
  local.on('will-download', event => event.preventDefault())
  const iconPath = process.platform !== 'darwin' && process.resourcesPath
    ? join(process.resourcesPath, 'icon.png')
    : ''
  const win = new BrowserWindow({
    width: 1440, height: 920, useContentSize: true, minWidth: 336, minHeight: 400,
    backgroundColor: '#f7f8fa',
    ...(iconPath && existsSync(iconPath) ? { icon: iconPath } : {}),
    ...options,
    webPreferences: {
      session: local, sandbox: true, contextIsolation: true, nodeIntegration: false,
      webSecurity: true, devTools: false, spellcheck: false,
      preload: join(root, 'preload.cjs'),
    },
  })
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  win.webContents.on('will-navigate', event => event.preventDefault())
  win.webContents.on('will-frame-navigate', event => event.preventDefault())
  return win
}

module.exports = { createWindow }
