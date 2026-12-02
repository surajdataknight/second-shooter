// the main process: one window, its menu, the app:// protocol that serves the page and the thumbnails,
// and the engine as a child process

import {
  app, BrowserWindow, dialog, ipcMain, Menu, net, protocol, session, shell,
  type MenuItemConstructorOptions,
} from 'electron';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { Engine, type EngineCommand } from './engine.js';
import {
  COMMANDS, type Command, type EngineEvent, type MenuAction, type MessageType, type Method, type ProjectInfo,
} from '../shared/protocol.js';

export const APP_ROOT = path.resolve(__dirname, '..', '..', '..');
const STATIC = path.join(APP_ROOT, 'static');
const WEB = path.join(APP_ROOT, 'build', 'web');
const PRELOAD = path.join(__dirname, '..', 'preload', 'preload.js');
const PAGE = 'app://ui/index.html';
const THUMB = /^\/thumbs\/([0-9a-f]{64})\.jpg$/;
// said outright, so the page's scripts are read as utf-8
const TYPES: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.jpg': 'image/jpeg',
};
const ENGINE_CLOSE_MS = 15_000;

export interface Dialogs {
  pickFolder(win: BrowserWindow, title: string, near?: string): Promise<string | null>;
  message(win: BrowserWindow, type: MessageType, text: string): Promise<void>;
  beep(): void;
}

export const nativeDialogs: Dialogs = {
  async pickFolder(win, title, near) {
    const r = await dialog.showOpenDialog(win, {
      title, properties: ['openDirectory'], defaultPath: near === undefined ? undefined : path.dirname(near),
    });
    return r.canceled || r.filePaths.length === 0 ? null : r.filePaths[0];
  },
  async message(win, type, text) {
    await dialog.showMessageBox(win, { type, title: 'Second Shooter', message: text, buttons: ['OK'], noLink: true });
  },
  beep() {
    shell.beep();
  },
};

export interface StartOptions {
  engine: EngineCommand;
  project?: string | null;
  show?: boolean;
  dialogs?: Dialogs;
}

export interface Running {
  window: BrowserWindow;
  engine: Engine;
  menu: Menu;
  loaded: Promise<void>;
}

// must run before the app is ready
export function registerScheme(): void {
  protocol.registerSchemesAsPrivileged([
    { scheme: 'app', privileges: { standard: true, secure: true, supportFetchAPI: true } },
  ]);
}

function notFound(): Response {
  return new Response('not found', { status: 404 });
}

function inside(root: string, rel: string): string | null {
  const file = path.resolve(root, rel);
  return file.startsWith(root + path.sep) ? file : null;
}

// the page, its scripts, and the open project's thumbnails; nothing else
async function serve(req: Request, thumbs: () => string | null): Promise<Response> {
  const url = new URL(req.url);
  if (url.host !== 'ui') return notFound();
  let name: string;
  try {
    name = decodeURIComponent(url.pathname);
  } catch {
    return notFound();
  }
  let file: string | null = null;
  const thumb = THUMB.exec(name);
  if (thumb !== null) {
    const folder = thumbs();
    file = folder === null ? null : path.join(folder, `${thumb[1]}.jpg`);
  } else if (name === '/index.html' || name === '/style.css') {
    file = path.join(STATIC, name.slice(1));
  } else if (name.startsWith('/js/')) {
    file = inside(WEB, name.slice('/js/'.length));
  }
  const type = file === null ? undefined : TYPES[path.extname(file)];
  if (file === null || type === undefined) return notFound();
  try {
    const r = await net.fetch(pathToFileURL(file).toString());
    if (!r.ok) return notFound();
    return new Response(r.body, { status: 200, headers: { 'content-type': type } });
  } catch {
    return notFound();
  }
}

// no outside requests, no permissions, no spellchecker (it downloads dictionaries), no new windows or navigation
function lockDown(): void {
  const s = session.defaultSession;
  s.setSpellCheckerEnabled(false);
  s.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
  s.setPermissionCheckHandler(() => false);
  s.webRequest.onBeforeRequest(
    { urls: ['http://*/*', 'https://*/*', 'ws://*/*', 'wss://*/*', 'ftp://*/*'] },
    (_details, callback) => callback({ cancel: true }),
  );
  app.on('web-contents-created', (_e, wc) => {
    wc.setWindowOpenHandler(() => ({ action: 'deny' }));
    wc.on('will-navigate', (e) => e.preventDefault());
    wc.on('will-attach-webview', (e) => e.preventDefault());
  });
}

function buildMenu(send: (a: MenuAction) => void, quit: () => void): Menu {
  // the menu only shows the keys; the page handles them, so none fires while a dialog is open
  const item = (label: string, action: MenuAction, accelerator?: string): MenuItemConstructorOptions => ({
    label, id: action, accelerator, registerAccelerator: false, click: () => send(action),
  });
  return Menu.buildFromTemplate([
    {
      label: 'Project',
      submenu: [
        item('New...', 'new', 'CmdOrCtrl+N'),
        item('Open...', 'open', 'CmdOrCtrl+O'),
        { type: 'separator' },
        { label: 'Quit', id: 'quit', click: quit },
      ],
    },
    {
      label: 'Import',
      submenu: [item('Rescan folder', 'rescan', 'F5'), item('Stop import', 'stop'), item('Failed files...', 'failed')],
    },
    {
      label: 'Groups',
      submenu: [
        item('Split here', 'split', 'S'),
        item('Merge with group above', 'merge', 'M'),
        item('Next close call', 'next', 'N'),
        { type: 'separator' },
        { label: 'Group by time only', id: 'method:time', type: 'radio', click: () => send('method:time') },
        {
          label: 'Group by time and look (perceptual hash)', id: 'method:time+phash', type: 'radio', checked: true,
          click: () => send('method:time+phash'),
        },
        item('Regroup now', 'regroup'),
      ],
    },
    { label: 'Cameras', submenu: [item('Clocks and joins...', 'cameras')] },
  ]);
}

export async function start(opts: StartOptions): Promise<Running> {
  await app.whenReady();
  const dialogs = opts.dialogs ?? nativeDialogs;
  let thumbs: string | null = null;
  let initial = opts.project ?? null;
  let engineClosed = false;
  let closing = false;

  lockDown();
  protocol.handle('app', (req) => serve(req, () => thumbs));

  const engine = new Engine(opts.engine);
  engine.start();

  const win = new BrowserWindow({
    width: 1280, height: 820, minWidth: 480, minHeight: 320,
    title: 'Second Shooter', backgroundColor: '#26282b', show: false,
    webPreferences: {
      preload: PRELOAD, contextIsolation: true, sandbox: true, nodeIntegration: false, spellcheck: false,
      backgroundThrottling: false,
    },
  });
  if (opts.show !== false) win.once('ready-to-show', () => win.show());

  const send = (channel: string, value: unknown): void => {
    if (!win.isDestroyed()) win.webContents.send(channel, value);
  };
  const menu = buildMenu((a) => send('menu', a), () => win.close());
  Menu.setApplicationMenu(menu);

  const setMethod = (m: Method): void => {
    const radio = menu.getMenuItemById(`method:${m}`);
    if (radio !== null) radio.checked = true;
  };
  // the protocol serves the thumbnails of the project the engine has open; the radio shows its grouping method
  const observe = (value: unknown): void => {
    if (value === null || typeof value !== 'object') return;
    const v = value as { project?: ProjectInfo; sheet?: { method?: Method }; method?: Method };
    if (v.project !== undefined) thumbs = v.project.thumbs;
    const method = v.sheet?.method ?? v.method;
    if (method !== undefined) setMethod(method);
  };

  const fromPage = (e: Electron.IpcMainInvokeEvent | Electron.IpcMainEvent): boolean =>
    !win.isDestroyed() && e.sender === win.webContents;

  ipcMain.handle('engine', async (e, cmd: unknown, args: unknown) => {
    if (!fromPage(e) || !COMMANDS.includes(cmd as Command)) {
      return { ok: false, error: { kind: 'bug', message: `not a request: ${String(cmd)}` } };
    }
    const reply = await engine.request(cmd as string, args ?? {});
    if (reply.ok) observe(reply.result);
    else if (reply.error.has_project === false) thumbs = null;
    return reply;
  });
  ipcMain.handle('pick-folder', (e, title: unknown, near: unknown) =>
    fromPage(e) ? dialogs.pickFolder(win, String(title), typeof near === 'string' ? near : undefined) : null);
  ipcMain.handle('message', (e, type: unknown, text: unknown) => {
    if (!fromPage(e)) return undefined;
    const kind: MessageType = type === 'warning' || type === 'info' ? type : 'error';
    return dialogs.message(win, kind, String(text));
  });
  ipcMain.on('beep', (e) => {
    if (fromPage(e)) dialogs.beep();
  });
  ipcMain.handle('initial-project', (e) => {
    if (!fromPage(e)) return null;
    const p = initial;
    initial = null;
    return p;
  });

  engine.on('event', (ev: EngineEvent) => {
    observe(ev);
    send('engine-event', ev);
  });
  engine.on('crash', async (code: number | null) => {
    if (!win.isDestroyed()) {
      const tail = engine.stderrTail.split('\n').slice(-8).join('\n');
      await dialogs.message(win, 'error',
        `The engine stopped unexpectedly (exit code ${code}). Second Shooter will close.${tail ? `\n\n${tail}` : ''}`);
    }
    app.quit();
  });
  win.webContents.on('render-process-gone', async (_e, details) => {
    await dialogs.message(win, 'error', `The window stopped unexpectedly (${details.reason}). Second Shooter will close.`);
    app.quit();
  });

  app.on('window-all-closed', () => app.quit());
  // the engine stops its import and closes the project before the app ends
  app.on('will-quit', (e) => {
    if (engineClosed) return;
    e.preventDefault();
    if (closing) return;
    closing = true;
    void engine.close(ENGINE_CLOSE_MS).then(() => {
      engineClosed = true;
      app.quit();
    });
  });

  const loaded = new Promise<void>((resolve) => win.webContents.once('did-finish-load', () => resolve()));
  await win.loadURL(PAGE);
  return { window: win, engine, menu, loaded };
}
