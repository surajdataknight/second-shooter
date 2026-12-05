// drives the real window for tests/test_window.py: starts it the way the app does, presses keys and menu items,
// reads what the page shows, and writes what it saw to a json file.
//     electron build/test/drive.js --args=FILE     (FILE: json with scenario, out, userData, engine, ...)

import { app, type BrowserWindow } from 'electron';
import fs from 'node:fs';
import path from 'node:path';
import { registerScheme, start, type Dialogs, type Running } from '../src/main/app.js';
import type { EngineCommand } from '../src/main/engine.js';

interface Args {
  scenario: string;
  out: string;
  userData: string;
  engine: EngineCommand;
  project?: string | null;
  show?: boolean;
  folders?: string[]; // answers to the folder pickers, in order
  gate?: string; // first_photo: the file that lets the held engine go on
  target?: string; // sheet: the photo to split at
  join?: [string, string]; // cameras: camera name -> the camera it is the same as
  rows?: number; // scroll_speed: how many screens to scroll
  burst?: string; // review: the first photo of a group of three or more
  rotated?: string; // review: a photo stored on its side (exif orientation 6)
  single?: string; // review: a photo alone in its group
  photo?: string; // compare_one: the photo to open
  split?: string; // demo_edit: the photo to split a group at
  merge?: string; // demo_edit: the first photo of a group to merge into the group above
  pair?: string; // demo_edit: kept on the sheet, then compared with the next photo of its group, which is kept too
  keep?: string[]; // demo_edit: more photos to keep on the sheet
}

interface Snapshot {
  state: string;
  pending: string;
  status: string;
  detail: string;
  hint: string | null;
  title: string;
  cursor: string | null;
  tiles: number;
  pictures: number;
}

const argFile = process.argv.find((a) => a.startsWith('--args='))!.slice('--args='.length);
const args: Args = JSON.parse(fs.readFileSync(argFile, 'utf8'));
app.setPath('userData', args.userData);
registerScheme();

const messages: { type: string; text: string }[] = [];
const choices: { type: string; text: string; buttons: string[] }[] = [];
const shown: string[] = [];
const asked: string[] = [];
let beeps = 0;
const consoleLines: string[] = [];
const answers = [...(args.folders ?? [])];
const dialogs: Dialogs = {
  async pickFolder(_win, title) {
    asked.push(title);
    return answers.shift() ?? null;
  },
  async message(_win, type, text) {
    messages.push({ type, text });
  },
  async choose(_win, type, text, buttons) {
    choices.push({ type, text, buttons });
    return 0; // the first button: show in folder
  },
  showFile(file) {
    shown.push(file);
  },
  beep() {
    beeps += 1;
  },
};

let run: Running;
let win: BrowserWindow;
const out: Record<string, unknown> = { scenario: args.scenario };

const js = <T>(code: string): Promise<T> => win.webContents.executeJavaScript(code, true);
const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

async function until(code: string, timeoutMs = 30_000): Promise<void> {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (await js<boolean>(`Boolean(${code})`)) return;
    await sleep(20);
  }
  throw new Error(`timed out waiting for: ${code}`);
}

const idle = (timeoutMs = 60_000): Promise<void> =>
  until("document.body.dataset.state === 'idle' && document.body.dataset.pending === '0'", timeoutMs);

async function snap(): Promise<Snapshot> {
  return js<Snapshot>(`(() => {
    const hint = document.getElementById('hint');
    const cur = document.querySelector('.tile.cursor');
    return {
      state: document.body.dataset.state, pending: document.body.dataset.pending,
      status: document.getElementById('status').textContent, detail: document.getElementById('detail').textContent,
      hint: hint.hidden ? null : hint.textContent, title: document.title,
      cursor: cur ? cur.dataset.pid : null,
      tiles: document.querySelectorAll('.tile').length,
      pictures: [...document.querySelectorAll('.tile img')].filter((i) => i.complete && i.naturalWidth > 0).length,
    };
  })()`);
}

// a key press the way the keyboard sends it; waits until the page has handled it and its request has returned
async function key(keyCode: string, modifiers: ('control' | 'shift')[] = []): Promise<void> {
  const before = await js<number>('window.__keys');
  const wc = win.webContents;
  wc.sendInputEvent({ type: 'keyDown', keyCode, modifiers });
  if (keyCode.length === 1) wc.sendInputEvent({ type: 'char', keyCode, modifiers });
  wc.sendInputEvent({ type: 'keyUp', keyCode, modifiers });
  await until(`window.__keys > ${before}`, 5_000);
  await until("document.body.dataset.pending === '0'", 30_000);
}

async function click(selector: string): Promise<void> {
  const r = await js<{ x: number; y: number } | null>(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const b = el.getBoundingClientRect();
    return { x: Math.round(b.left + b.width / 2), y: Math.round(b.top + b.height / 2) };
  })()`);
  if (r === null) throw new Error(`nothing to click: ${selector}`);
  const wc = win.webContents;
  wc.sendInputEvent({ type: 'mouseDown', x: r.x, y: r.y, button: 'left', clickCount: 1 });
  wc.sendInputEvent({ type: 'mouseUp', x: r.x, y: r.y, button: 'left', clickCount: 1 });
  await sleep(50);
  await until("document.body.dataset.pending === '0'");
}

async function menu(id: string): Promise<void> {
  const item = run.menu.getMenuItemById(id);
  if (item === null) throw new Error(`no menu item ${id}`);
  item.click();
  await sleep(50);
  await until("document.body.dataset.pending === '0'");
}

// scrolls through the whole sheet and lists every tile, header and keep mark the page drew on the way
async function scan(): Promise<{
  order: string[]; groupOf: Record<string, number>; headers: { text: string; manual: boolean }[]; kept: string[];
}> {
  return js(`(() => {
    const s = document.getElementById('sheet');
    const keep = s.scrollTop;
    const order = [], groupOf = {}, headers = [], keptOf = {};
    for (let top = 0; ; top += Math.max(1, s.clientHeight - 200)) {
      s.scrollTop = top;
      s.dispatchEvent(new Event('scroll'));
      for (const t of document.querySelectorAll('.tile')) {
        order[Number(t.dataset.i)] = t.dataset.pid;
        groupOf[t.dataset.pid] = Number(t.dataset.g);
        keptOf[t.dataset.pid] = t.classList.contains('kept');
      }
      for (const h of document.querySelectorAll('.header')) {
        headers[Number(h.dataset.g)] = { text: h.textContent, manual: h.classList.contains('manual') };
      }
      if (s.scrollTop + s.clientHeight >= s.scrollHeight - 1) break;
    }
    s.scrollTop = keep;
    s.dispatchEvent(new Event('scroll'));
    return { order, groupOf, headers, kept: order.filter((p) => keptOf[p]) };
  })()`);
}

async function failedList(): Promise<string> {
  await menu('failed');
  const text = await js<string>("document.getElementById('failed-list').textContent");
  await js("document.getElementById('failed-dialog').close()");
  return text;
}

async function shot(name: string): Promise<void> {
  // the last change must be painted first; a hidden window does not paint at all
  await js('new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))');
  const img = await win.webContents.capturePage();
  fs.writeFileSync(path.join(path.dirname(args.out), `${name}.png`), img.toPNG());
}

const groupsIn = (status: string): number => Number(/(\d+) groups/.exec(status)?.[1] ?? NaN);

// the cursor onto a photo, by the arrow keys
async function goTo(pid: string): Promise<void> {
  await key('Home');
  for (let i = 0; i < 500 && (await snap()).cursor !== pid; i++) await key('Right');
  if ((await snap()).cursor !== pid) throw new Error(`cannot reach ${pid}`);
}

interface PaneView {
  pid: string | null;
  loaded: string | null;
  hidden: boolean;
  cap: string;
  kept: boolean;
  nw: number;
  nh: number;
  w: number;
  h: number;
  left: number;
  top: number;
  W: number;
  H: number;
  x: number; // the pane's place in the window
  y: number;
  u: number; // the photo spot (0-1) at the pane's middle
  v: number;
}

interface CompareView {
  view: string;
  dpr: number;
  status: string;
  left: PaneView;
  right: PaneView;
}

async function compareView(): Promise<CompareView> {
  return js<CompareView>(`(() => {
    const side = (id) => {
      const p = document.getElementById(id);
      const img = p.querySelector('img');
      const b = p.getBoundingClientRect();
      const m = img ? new DOMMatrixReadOnly(getComputedStyle(img).transform) : null;
      const w = img ? parseFloat(img.style.width) : 0, h = img ? parseFloat(img.style.height) : 0;
      const left = m ? m.m41 : 0, top = m ? m.m42 : 0;
      return {
        pid: p.dataset.pid ?? null, loaded: p.dataset.loaded ?? null, hidden: p.hidden,
        cap: p.querySelector('.cap').textContent, kept: p.classList.contains('kept'),
        nw: img ? img.naturalWidth : 0, nh: img ? img.naturalHeight : 0, w, h, left, top,
        W: p.clientWidth, H: p.clientHeight, x: b.left, y: b.top,
        u: w ? (p.clientWidth / 2 - left) / w : 0, v: h ? (p.clientHeight / 2 - top) / h : 0,
      };
    };
    return { view: document.body.dataset.view, dpr: devicePixelRatio, status: document.getElementById('status').textContent,
      left: side('pane-left'), right: side('pane-right') };
  })()`);
}

// waits until both panes show their photos, read
async function shown2(): Promise<CompareView> {
  await until(`(() => {
    const ok = (id) => { const p = document.getElementById(id); return p.hidden || p.dataset.loaded === 'yes' || p.dataset.loaded === 'failed'; };
    return ok('pane-left') && ok('pane-right');
  })()`, 10_000);
  return compareView();
}

async function mouse(type: 'mouseDown' | 'mouseUp' | 'mouseMove', x: number, y: number, shift = false): Promise<void> {
  win.webContents.sendInputEvent({
    type, x: Math.round(x), y: Math.round(y), button: 'left', clickCount: 1, modifiers: shift ? ['shift'] : [],
  });
  await sleep(30);
}

async function dragBy(pane: PaneView, dx: number, dy: number, shift = false): Promise<void> {
  const x = pane.x + pane.W / 2;
  const y = pane.y + pane.H / 2;
  await mouse('mouseMove', x, y);
  await mouse('mouseDown', x, y, shift);
  for (let k = 1; k <= 5; k++) await mouse('mouseMove', x + (dx * k) / 5, y + (dy * k) / 5, shift);
  await mouse('mouseUp', x + dx, y + dy, shift);
}

const keptTiles = (): Promise<string[]> =>
  js<string[]>(`[...document.querySelectorAll('.tile.kept')].map((t) => t.dataset.pid)`);

const scenarios: Record<string, () => Promise<void>> = {
  // import, keys, mouse, split and merge, failed files, reopen
  async sheet() {
    await idle();
    const first = await snap();
    const s = await scan();
    out.first = first;
    out.scan = s;
    const moves: Record<string, string | null> = {};
    await key('Home');
    moves.home = (await snap()).cursor;
    await key('Right');
    moves.right = (await snap()).cursor;
    await key('PageDown');
    moves.pagedown = (await snap()).cursor;
    await key('Down');
    moves.down = (await snap()).cursor;
    await key('End');
    moves.end = (await snap()).cursor;
    await key('Home');
    await key('n');
    moves.next_close_call = (await snap()).cursor;
    moves.next_close_call_marked = String(await js('Boolean(document.querySelector(".tile.cursor.close"))'));
    await key('Home');
    await click(`.tile[data-i="2"]`);
    moves.click = (await snap()).cursor;
    await key('Home');
    const beepsBefore = beeps;
    await key('m'); // the first group has no group above
    moves.merge_first_beeps = String(beeps - beepsBefore);
    out.moves = moves;

    await key('Home');
    for (let i = 0; i < s.order.length && (await snap()).cursor !== args.target; i++) await key('Right');
    const before = await snap();
    await key('s');
    const split = await snap();
    const after = await scan();
    const g = after.groupOf[args.target!];
    const i = after.order.indexOf(args.target!);
    const splitHeader = { ...after.headers[g], starts: i > 0 && after.groupOf[after.order[i - 1]] !== g };
    await key('m');
    const merged = await snap();
    out.edit = { before, split, splitHeader, merged, groups: [groupsIn(before.status), groupsIn(split.status), groupsIn(merged.status)] };

    await menu('failed');
    out.failed = await js(`(() => {
      const d = document.getElementById('failed-dialog');
      return { open: d.open, text: document.getElementById('failed-list').textContent };
    })()`);
    await key('s'); // the sheet ignores keys while a dialog is open
    out.keyInDialog = (await snap()).status;
    await js("document.getElementById('failed-dialog').close()");

    await menu('open');
    await until("document.body.dataset.state === 'importing' || document.body.dataset.pending === '0'");
    await idle();
    out.reopened = await snap();
    out.asked = asked;
    await shot('sheet');
  },

  // keep marks, the compare view, undo and redo, the export
  async review() {
    await idle();
    const s = await scan();
    out.scan = s;
    const burst = args.burst!;
    const group = s.order.filter((p) => s.groupOf[p] === s.groupOf[burst]);
    out.group = group;
    // photos are served by id only
    out.served = await js(`Promise.all(['photo/0123456789ab', 'photo/..%2Fproject.sqlite', 'photo/${burst}'].map((u) =>
      new Promise((r) => { const i = new Image(); i.onload = () => r('loaded'); i.onerror = () => r('error'); i.src = u; })))`);

    await goTo(burst);
    await key('k');
    await shot('kept');
    out.keptOnSheet = { tiles: await keptTiles(), view: await snap() };

    // compare: the cursor photo on the left, the next of its group on the right
    await key('Enter');
    const opened = await shown2();
    await shot('compare');
    await key('Right');
    const stepped = await shown2();
    await key('Left');
    const back = await shown2();
    out.compare = { opened, stepped, back };

    // 100% at the middle of the left pane: one photo pixel per screen pixel
    await mouse('mouseMove', opened.left.x + opened.left.W / 2, opened.left.y + opened.left.H / 2);
    await key('z');
    const full = await compareView();
    await shot('compare-full');
    await dragBy(full.left, -120, -60);
    const panned = await compareView();
    await dragBy(panned.right, 80, 40, true);
    const alone = await compareView();
    await key('z');
    const fit = await compareView();
    // a click on a spot zooms there
    await mouse('mouseMove', fit.right.x + fit.right.W / 2 + 50, fit.right.y + fit.right.H / 2);
    await mouse('mouseDown', fit.right.x + fit.right.W / 2 + 50, fit.right.y + fit.right.H / 2);
    await mouse('mouseUp', fit.right.x + fit.right.W / 2 + 50, fit.right.y + fit.right.H / 2);
    const clicked = await compareView();
    await key('z');
    out.zoom = { full, panned, alone, fit, clicked };

    // 2 keeps the right photo, 1 unkeeps the left; up makes the right one the favourite; esc goes back
    await key('2');
    const keptRight = await compareView();
    await key('1');
    const unkeptLeft = await compareView();
    await key('Up');
    const promoted = await shown2();
    await key('Escape');
    out.keys = { keptRight, unkeptLeft, promoted, back: await snap(), view: (await compareView()).view };
    out.keptAfterCompare = await keptTiles();

    // undo and redo: the keep marks, then a split
    await key('Z', ['control']);
    const undoKeep = { tiles: await keptTiles(), view: await snap() };
    await key('Y', ['control']);
    const redoKeep = { tiles: await keptTiles(), view: await snap() };
    await goTo(group[1]);
    const counted = async (): Promise<Snapshot & { groups: number }> => ({ ...(await snap()), groups: (await scan()).headers.length });
    const before = await counted();
    await key('s');
    const split = await counted();
    await key('Z', ['control']);
    const undoSplit = await counted();
    await key('Y', ['control']);
    const redoSplit = await counted();
    await key('Z', ['control']);
    const undoAgain = await counted();
    out.history = { undoKeep, redoKeep, before, split, undoSplit, redoSplit, undoAgain };

    // the rotated photo comes out the right way up; a photo alone in its group opens alone
    await goTo(args.rotated!);
    await key('Enter');
    const rotated = await shown2();
    await key('Escape');
    await goTo(args.single!);
    await key('Enter');
    const single = await shown2();
    const beepsBefore = beeps;
    await key('Right');
    const singleBeeps = beeps - beepsBefore;
    await key('Escape');
    out.views = { rotated, single, singleBeeps };

    // export: a message with show in folder, which is chosen
    await key('E', ['control']);
    const end = Date.now() + 10_000;
    while (shown.length === 0 && Date.now() < end) await sleep(20);
    out.exported = { choices, shown, view: await snap() };
    await shot('review');
  },

  // the demo, first sitting: the import, two groups put right, a pair kept by comparing, more keeps on the sheet;
  // then the window closes
  async demo_edit() {
    await idle();
    out.first = await snap();
    out.scan = await scan();
    out.failed = await failedList();
    await goTo(args.split!);
    await key('s');
    await goTo(args.merge!);
    await key('m');
    await goTo(args.pair!);
    await key('k');
    await key('Enter');
    out.pair = await shown2();
    await key('2');
    out.pairKept = await compareView();
    await key('Escape');
    for (const pid of args.keep!) {
      await goTo(pid);
      await key('k');
    }
    out.edited = await scan();
    out.view = await snap();
  },

  // second sitting: the same project opened again, then the export
  async demo_check() {
    await idle();
    out.first = await snap();
    out.scan = await scan();
    out.failed = await failedList();
    await key('E', ['control']);
    const end = Date.now() + 10_000;
    while (shown.length === 0 && Date.now() < end) await sleep(20);
    out.exported = { choices, shown, view: await snap() };
  },

  // one photo opened in the compare view
  async compare_one() {
    await idle();
    await goTo(args.photo!);
    await key('Enter');
    out.view = await shown2();
  },

  // the first photo of an import shows while the engine holds back the rest
  async first_photo() {
    await until('document.querySelectorAll(".tile img").length > 0 && [...document.querySelectorAll(".tile img")].some((i) => i.complete && i.naturalWidth > 0)', 20_000);
    out.early = await snap();
    fs.writeFileSync(args.gate!, 'go');
    await idle();
    out.done = await snap();
  },

  // a project open in another window is refused and the window stays empty
  async refused() {
    const end = Date.now() + 15_000;
    while (messages.length === 0 && Date.now() < end) await sleep(20);
    await until("document.body.dataset.pending === '0'");
    out.view = await snap();
  },

  // the cameras dialog joins one body seen in two folders, and the sheet regroups
  async cameras() {
    await idle();
    out.before = await scan();
    await menu('cameras');
    const [who, target] = args.join!;
    const row = `#cameras-rows tr:has(td.name)`;
    out.dialog = await js(`(() => {
      const rows = [...document.querySelectorAll(${JSON.stringify(row)})];
      const mine = rows.find((r) => r.querySelector('.name').textContent === ${JSON.stringify(who)});
      const box = mine.querySelector('select');
      const option = [...box.options].find((o) => o.text === ${JSON.stringify(target)});
      box.value = option.value;
      box.dispatchEvent(new Event('change'));
      const theirs = rows.find((r) => r.querySelector('.name').textContent === ${JSON.stringify(target)});
      return {
        open: document.getElementById('cameras-dialog').open,
        names: rows.map((r) => r.querySelector('.name').textContent),
        disabled: mine.querySelector('input').disabled,
        shows: mine.querySelector('input').value,
        theirs: theirs.querySelector('input').value,
      };
    })()`);
    await js("document.getElementById('cameras-apply').click()");
    await until("!document.getElementById('cameras-dialog').open", 10_000);
    await idle();
    out.after = await scan();
    out.view = await snap();
  },

  // the other menu items and their keys: new project, rescan, stop, the grouping method, regroup, open
  async menus() {
    await until("document.body.dataset.state === 'none' && document.body.dataset.pending === '0'");
    out.empty = await snap();
    await key('N', ['control']);
    await until("document.body.dataset.state !== 'none'", 10_000);
    await idle();
    out.created = await snap();
    await key('F5');
    await idle();
    out.rescanned = await snap();
    await menu('stop'); // nothing to stop: changes nothing
    const checked = (): Record<string, boolean> => ({
      time: run.menu.getMenuItemById('method:time')!.checked,
      phash: run.menu.getMenuItemById('method:time+phash')!.checked,
      dinov2: run.menu.getMenuItemById('method:time+dinov2')!.checked,
    });
    out.radio_at_start = checked();
    await menu('method:time+dinov2'); // without the look model: a message names the command, the radio goes back
    await idle();
    out.dinov2 = { status: (await snap()).status, radio: checked() };
    await menu('method:time');
    await idle();
    out.time = { status: (await snap()).status, radio: checked() };
    await menu('regroup');
    await idle();
    await menu('method:time+phash');
    await idle();
    out.phash = { status: (await snap()).status, radio: checked() };
    await key('O', ['control']); // the picker is cancelled: nothing changes
    await sleep(200);
    await until("document.body.dataset.pending === '0'");
    out.cancelled = await snap();
    out.asked = asked;
  },

  // opens the project and waits; the test ends the window from outside
  async hold() {
    await idle();
    out.view = await snap();
    out.main_pid = process.pid;
    out.engine_pid = run.engine.pid;
    out.saved = true;
    fs.writeFileSync(args.out, JSON.stringify(out, null, 1));
    await sleep(120_000);
  },

  // a picture of the window after the import, for a look by eye
  async shot() {
    await idle();
    await key('Home');
    await key('n');
    out.view = await snap();
    await shot('shot');
  },

  // frame times while the sheet scrolls smoothly through the whole shoot
  async scroll_speed() {
    await idle(600_000);
    out.view = await snap();
    // chrome's own account of each slow frame: script, style and layout, or neither (the page was not busy)
    await js(`window.__loaf = [];
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) {
          window.__loaf.push({ at: e.startTime, ms: e.duration, blocking: e.blockingDuration,
            render: e.renderStart ? e.startTime + e.duration - e.renderStart : 0,
            layout: e.styleAndLayoutStart ? e.startTime + e.duration - e.styleAndLayoutStart : 0,
            scripts: e.scripts.map((x) => ({ ms: Math.round(x.duration), what: x.invoker, src: x.sourceFunctionName })) });
        }
      }).observe({ type: 'long-animation-frame' });`);
    out.frames = await js(`new Promise((resolve) => {
      const s = document.getElementById('sheet');
      const times = [];
      let last = performance.now();
      const start = last;
      const end = s.scrollHeight - s.clientHeight;
      const speed = 2000 / 1000; // px per ms
      let blank = 0;
      const blanks = [];
      function step(now) {
        times.push(now - last);
        last = now;
        s.scrollTop = Math.min(end, (now - start) * speed);
        // pictures in view that are not drawn yet
        const top = s.scrollTop, bottom = top + s.clientHeight;
        const imgs = [...document.querySelectorAll('.tile img')].filter((i) => {
          const b = i.parentElement.getBoundingClientRect(), v = s.getBoundingClientRect();
          return b.bottom > v.top && b.top < v.bottom;
        });
        const missing = imgs.filter((i) => !(i.complete && i.naturalWidth > 0)).length;
        if (missing) blanks.push([times.length - 1, missing]);
        blank = Math.max(blank, missing);
        if (s.scrollTop >= end) resolve({ count: times.length, times, blank, blanks, height: s.scrollHeight, start, loaf: window.__loaf });
        else requestAnimationFrame(step);
      }
      requestAnimationFrame(step);
    })`);
    out.metrics = app.getAppMetrics().map((p) => ({ type: p.type, mb: Math.round(p.memory.workingSetSize / 1024) }));
  },
};

async function main(): Promise<void> {
  const scenario = scenarios[args.scenario];
  if (scenario === undefined) throw new Error(`no scenario ${args.scenario}`);
  run = await start({ engine: args.engine, project: args.project ?? null, show: args.show ?? false, dialogs });
  win = run.window;
  win.webContents.on('console-message', (e) => consoleLines.push(`${e.level}: ${e.message}`));
  await run.loaded;
  // counts key presses after the page's own handler has run
  await js("window.__keys = 0; window.__seen = []; window.addEventListener('keydown', (e) => { window.__keys += 1; window.__seen.push([e.key, e.code, e.defaultPrevented]); })");
  out.visibility = await js('document.visibilityState');
  await scenario();
}

main()
  .catch(async (err: unknown) => {
    out.error = err instanceof Error ? err.stack ?? err.message : String(err);
    try {
      out.at_error = await snap();
    } catch {
      // the page itself may be gone
    }
  })
  .finally(async () => {
    out.console = consoleLines;
    out.messages = messages;
    try {
      out.keys_seen = await js('window.__seen');
    } catch {
      // the page may be gone
    }
    out.beeps = beeps;
    out.saved = true;
    fs.writeFileSync(args.out, JSON.stringify(out, null, 1));
    win?.close();
    setTimeout(() => app.quit(), 100);
  });
