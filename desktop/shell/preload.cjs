const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('loop', Object.freeze({
  status: () => ipcRenderer.invoke('loop:status'),
  history: () => ipcRenderer.invoke('loop:history'),
  issue: (id, ref) => ipcRenderer.invoke('loop:issue', id, ref),
  cancelIssue: (id, ref) => ipcRenderer.invoke('loop:cancelIssue', id, ref),
  preview: () => ipcRenderer.invoke('loop:preview'),
  select: () => ipcRenderer.invoke('loop:select'),
}))
