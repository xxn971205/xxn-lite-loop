const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('loop', Object.freeze({
  status: () => ipcRenderer.invoke('loop:status'),
  history: () => ipcRenderer.invoke('loop:history'),
  finishScan: (id, accepted) => ipcRenderer.invoke('loop:finishScan', id, accepted),
  configPreview: (id, edits) => ipcRenderer.invoke('loop:configPreview', id, edits),
  configApply: (id, token) => ipcRenderer.invoke('loop:configApply', id, token),
  retro: id => ipcRenderer.invoke('loop:retro', id),
  config: id => ipcRenderer.invoke('loop:config', id),
  verification: (id, ref, plan) => ipcRenderer.invoke('loop:verification', id, ref, plan),
  issue: (id, ref) => ipcRenderer.invoke('loop:issue', id, ref),
  cancelIssue: (id, ref) => ipcRenderer.invoke('loop:cancelIssue', id, ref),
  preview: () => ipcRenderer.invoke('loop:preview'),
  select: () => ipcRenderer.invoke('loop:select'),
}))
