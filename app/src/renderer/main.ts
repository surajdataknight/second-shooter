// the page: wires the contact sheet and the compare view to the keys, the menu and the engine's events

import type { MenuAction, ShooterApi } from '../shared/protocol.js';
import { Compare } from './compare.js';
import { closeDialogs, dialogOpen, showCameras, showFailed } from './dialogs.js';
import { ContactSheet } from './sheet.js';

declare global {
  interface Window {
    shooter: ShooterApi;
  }
}

const api = window.shooter;
const el = (id: string): HTMLElement => document.getElementById(id)!;
const sheet = new ContactSheet(api, el('sheet'), el('canvas'), el('hint'), el('status'), el('detail'));
const compare = new Compare(el('compare'), sheet, () => api.beep());
sheet.changed = () => compare.refresh();
document.body.dataset.view = 'sheet';

async function openProject(folder: string, source?: string): Promise<void> {
  closeDialogs();
  compare.close(false);
  const r = source === undefined
    ? await sheet.call('open', { folder })
    : await sheet.call('create', { folder, source });
  if (!r.ok && r.error.has_project === false) sheet.closed();
  await sheet.settle(r, (opened) => sheet.opened(opened));
}

async function newProject(): Promise<void> {
  const source = await api.pickFolder('Choose the folder of photos (it is only read, never changed)');
  if (source === null) return;
  const folder = await api.pickFolder(
    'Choose or create an empty folder for the project (not inside the photo folder)', source,
  );
  if (folder === null) return;
  await openProject(folder, source);
}

async function askOpenProject(): Promise<void> {
  const folder = await api.pickFolder('Choose a project folder');
  if (folder !== null) await openProject(folder);
}

async function rescan(): Promise<void> {
  if (sheet.project === null) return;
  await sheet.settle(await sheet.call('rescan', {}), (r) => {
    if (r.started) sheet.importStarted();
  });
}

async function stopImport(): Promise<void> {
  if (sheet.project !== null) await sheet.settle(await sheet.call('stop', {}), () => undefined);
}

function keep(): void {
  if (compare.isOpen) void compare.keep(0);
  else void sheet.toggleKeep();
}

function onMenu(a: MenuAction): void {
  switch (a) {
    case 'new': void newProject(); break;
    case 'open': void askOpenProject(); break;
    case 'export': void sheet.exportKeepers(); break;
    case 'undo': void sheet.undo(); break;
    case 'redo': void sheet.undo(true); break;
    case 'keep': keep(); break;
    case 'compare': if (!compare.isOpen) compare.open(sheet.cursor); break;
    case 'rescan': void rescan(); break;
    case 'stop': void stopImport(); break;
    case 'failed': void showFailed(sheet); break;
    case 'split': void sheet.split(); break;
    case 'merge': void sheet.merge(); break;
    case 'next': sheet.nextCloseCall(); break;
    case 'method:time': void sheet.regroup('time'); break;
    case 'method:time+phash': void sheet.regroup('time+phash'); break;
    case 'method:time+dinov2': void sheet.regroup('time+dinov2'); break;
    case 'regroup': void sheet.regroup(); break;
    case 'cameras': void showCameras(sheet); break;
  }
}

// keys that work in both views
const everywhere: Record<string, () => void> = {
  'Ctrl+n': () => void newProject(),
  'Ctrl+o': () => void askOpenProject(),
  'Ctrl+e': () => void sheet.exportKeepers(),
  'Ctrl+z': () => void sheet.undo(),
  'Ctrl+y': () => void sheet.undo(true),
  F5: () => void rescan(),
};

const onSheet: Record<string, () => void> = {
  ArrowLeft: () => sheet.move(-1),
  ArrowRight: () => sheet.move(1),
  ArrowUp: () => sheet.moveRow(-1),
  ArrowDown: () => sheet.moveRow(1),
  PageUp: () => sheet.moveGroup(-1),
  PageDown: () => sheet.moveGroup(1),
  Home: () => sheet.moveTo(0),
  End: () => sheet.moveTo(-1),
  Enter: () => compare.open(sheet.cursor),
  k: () => void sheet.toggleKeep(),
  s: () => void sheet.split(),
  m: () => void sheet.merge(),
  n: () => sheet.nextCloseCall(),
};

// every key of the window, the menu's too: the menu only shows them
window.addEventListener('keydown', (e) => {
  if (dialogOpen() || e.altKey || e.metaKey) return;
  const name = (e.ctrlKey ? 'Ctrl+' : '') + (e.key.length === 1 ? e.key.toLowerCase() : e.key);
  const fn = everywhere[name] ?? (compare.isOpen ? undefined : onSheet[name]);
  if (fn !== undefined) fn();
  else if (!(compare.isOpen && !e.ctrlKey && compare.key(name))) return;
  e.preventDefault();
});

api.onEvent((ev) => sheet.onEvent(ev));
api.onMenu(onMenu);

const initial = await api.initialProject();
if (initial !== null) await openProject(initial);
else sheet.relayout();
