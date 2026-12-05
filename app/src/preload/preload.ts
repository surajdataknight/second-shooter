// the only bridge between the page and the main process: the page sees window.shooter and nothing of node

import { contextBridge, ipcRenderer } from 'electron';
import type { ShooterApi } from '../shared/protocol.js';

const api: ShooterApi = {
  engine: (cmd, args) => ipcRenderer.invoke('engine', cmd, args),
  onEvent: (fn) => {
    ipcRenderer.on('engine-event', (_e, ev) => fn(ev));
  },
  onMenu: (fn) => {
    ipcRenderer.on('menu', (_e, action) => fn(action));
  },
  pickFolder: (title, near) => ipcRenderer.invoke('pick-folder', title, near),
  message: (type, text) => ipcRenderer.invoke('message', type, text),
  choose: (type, text, buttons) => ipcRenderer.invoke('choose', type, text, buttons),
  showFile: (file) => ipcRenderer.invoke('show-file', file),
  beep: () => ipcRenderer.send('beep'),
  initialProject: () => ipcRenderer.invoke('initial-project'),
};

contextBridge.exposeInMainWorld('shooter', api);
