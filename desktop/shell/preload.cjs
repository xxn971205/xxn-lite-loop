const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('loop', Object.freeze({
  status: () => ipcRenderer.invoke('loop:status'),
  history: () => ipcRenderer.invoke('loop:history'),
  preview: () => ipcRenderer.invoke('loop:preview'),
  select: () => ipcRenderer.invoke('loop:select'),
}))
