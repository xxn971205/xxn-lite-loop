const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('loop', Object.freeze({
  status: () => ipcRenderer.invoke('loop:status'),
  select: () => ipcRenderer.invoke('loop:select'),
}))
