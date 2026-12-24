'use strict';

const { contextBridge, ipcRenderer } = require('electron');

if (process.isMainFrame && location.protocol === 'http:' && location.hostname === '127.0.0.1') {
  contextBridge.exposeInMainWorld('sbDesktop', {
    isDesktop: true,
    notify: (title, body, threadId) => ipcRenderer.invoke('sb:notify', title, body, threadId),
    setAutostart: enabled => ipcRenderer.invoke('sb:auto-set', enabled),
    getAutostart: () => ipcRenderer.invoke('sb:auto-get'),
    pickFolder: start => ipcRenderer.invoke('sb:pick-folder', typeof start === 'string' ? start : ''),
    saveDownload: (name, data) => ipcRenderer.invoke('sb:save-download', String(name), data),
    onOpenThread(callback) {
      if (typeof callback !== 'function') throw new TypeError('需要回调函数');
      ipcRenderer.on('sb:thread', (_event, id) => callback(id));
    },
    onRemoteToggle(callback) {
      if (typeof callback !== 'function') throw new TypeError('需要回调函数');
      ipcRenderer.on('sb:remote-toggle', () => callback());
    }
  });

  if (process.argv.includes('--sb-test-bridge')) {
    contextBridge.exposeInMainWorld('sbDesktopTest', {
      close: () => ipcRenderer.invoke('sb:test-close'),
      minimize: () => ipcRenderer.invoke('sb:test-minimize'),
      minimized: () => ipcRenderer.invoke('sb:test-minimized'),
      restore: () => ipcRenderer.invoke('sb:test-restore'),
      visible: () => ipcRenderer.invoke('sb:test-visible'),
      open: () => ipcRenderer.invoke('sb:test-open'),
      quit: () => ipcRenderer.invoke('sb:test-quit')
    });
  }
}
