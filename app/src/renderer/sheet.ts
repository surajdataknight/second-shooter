// the contact sheet: thumbnails per group under a header, filled in while the import runs.
// keys: arrows move, page up/down jump a group, home/end, s splits the group at the current photo,
// m merges the current group with the one above, n jumps to the next close call, k keeps or unkeeps the photo.
// only the tiles in view are in the page, so a shoot of thousands of photos scrolls and holds little memory

import type {
  Command, Commands, Edited, EngineEvent, Member, Method, Opened, PhotoInfo, Reply, Sheet, SheetGroup, ShooterApi,
} from '../shared/protocol.js';
import { detailText, headerText, statusText, type Shown } from './text.js';

export const TILE = 168;
export const PAD = 8;
export const HEADER_H = 26;
export const GROUP_GAP = 12;
export const OPEN_HINT = 'Project > New... to choose a folder of photos, or Project > Open... for an existing project.';
const BUSY_EDIT = 'Wait for the import to finish before changing groups.';

interface Item {
  y: number;
  group: number;
  pid: string | null; // null for the group's header
}

function bisectLeft(a: number[], x: number): number {
  let lo = 0;
  let hi = a.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (a[mid] < x) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function bisectRight(a: number[], x: number): number {
  let lo = 0;
  let hi = a.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (x < a[mid]) hi = mid;
    else lo = mid + 1;
  }
  return lo;
}

export class ContactSheet {
  project: Opened['project'] | null = null;
  photos = new Map<string, PhotoInfo>();
  groups: SheetGroup[] = [];
  incoming: string[] = [];
  members: Record<string, Member> = {};
  closeCalls: Record<string, string> = {};
  method: Method = 'time+dinov2';
  lookModel = true;
  importing = false;
  importStage: 'files' | 'looks' = 'files';
  importTotal = 0;
  importDone = 0;
  failed = 0;
  cursor: string | null = null;
  keeps = new Set<string>();
  // told after the groups or the keep marks change (the compare view listens)
  changed: () => void = () => undefined;

  // layout
  private items: Item[] = [];
  private ys: number[] = [];
  private pos = new Map<string, [number, number]>();
  private order: string[] = [];
  private index = new Map<string, number>();
  private groupOf = new Map<string, number>();
  private shown: Shown[] = [];
  private width = 0;
  private version = 0;
  private live = new Map<string, HTMLElement>();
  private badThumbs = new Set<string>();
  private thumbRound = 0;
  private relayoutQueued = false;
  private pending = 0;

  constructor(
    private api: ShooterApi,
    private sheetEl: HTMLElement,
    private canvas: HTMLElement,
    private hintEl: HTMLElement,
    private statusEl: HTMLElement,
    private detailEl: HTMLElement,
  ) {
    sheetEl.addEventListener('scroll', () => this.render(), { passive: true });
    new ResizeObserver(() => this.relayout()).observe(sheetEl);
    canvas.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      const tile = (e.target as HTMLElement).closest<HTMLElement>('.tile');
      if (tile?.dataset.pid !== undefined) this.setCursor(tile.dataset.pid);
    });
    this.markState();
  }

  // talking to the engine

  async call<C extends Command>(cmd: C, args: Commands[C][0]): Promise<Reply<Commands[C][1]>> {
    this.pending += 1;
    this.markState();
    try {
      return await this.api.engine(cmd, args);
    } finally {
      this.pending -= 1;
      this.markState();
    }
  }

  // shows a refusal by its kind: busy on the status line, bell as a beep, the rest in a box; true on a result
  async settle<T>(r: Reply<T>, ok: (v: T) => void): Promise<boolean> {
    if (r.ok) {
      ok(r.result);
      this.markState();
      return true;
    }
    const e = r.error;
    if (e.kind === 'busy') this.note(e.message);
    else if (e.kind === 'bell') this.api.beep();
    else if (e.kind === 'info') await this.api.message('info', e.message);
    else if (e.kind === 'bug' || e.kind === 'engine') await this.api.message('error', `Something went wrong: ${e.message}`);
    else if (e.kind !== 'none') await this.api.message('error', e.message);
    return false;
  }

  // test hooks and styling read the state off the body
  private markState(): void {
    const b = document.body.dataset;
    b.state = this.project === null ? 'none' : this.importing ? 'importing' : 'idle';
    b.pending = String(this.pending);
  }

  // projects

  opened(o: Opened): void {
    this.project = o.project;
    document.title = `Second Shooter - ${o.project.name}`;
    this.cursor = null;
    this.incoming = [];
    this.failed = o.failed;
    this.importing = o.importing;
    this.importTotal = 0;
    this.importDone = 0;
    this.badThumbs.clear();
    this.sheetEl.scrollTop = 0;
    this.loadSheet(o.sheet);
    if (o.project.source_missing) void this.api.message('warning', `The photo folder is not available:\n${o.project.source}`);
  }

  closed(): void {
    this.project = null;
    document.title = 'Second Shooter';
    this.photos = new Map();
    this.groups = [];
    this.incoming = [];
    this.members = {};
    this.closeCalls = {};
    this.keeps = new Set();
    this.cursor = null;
    this.importing = false;
    this.failed = 0;
    this.relayout();
    this.updateStatus();
  }

  loadSheet(s: Sheet): void {
    this.photos = new Map(s.photos.map((p) => [p.photo_id, p]));
    this.members = s.members;
    this.closeCalls = s.close_calls;
    this.groups = s.groups;
    this.method = s.method;
    this.lookModel = s.look_model;
    this.keeps = new Set(s.keeps);
    this.thumbRound += 1;
    this.relayout();
    this.updateStatus();
    this.changed();
  }

  importStarted(): void {
    this.importing = true;
    this.incoming = [];
    this.importStage = 'files';
    this.importTotal = 0;
    this.importDone = 0;
    this.updateStatus();
  }

  onEvent(ev: EngineEvent): void {
    if (this.project === null) return;
    switch (ev.event) {
      case 'import':
        if (ev.kind === 'start') {
          this.importTotal = ev.total;
          this.failed = 0;
        } else if (ev.kind === 'progress') {
          this.importStage = ev.stage;
          this.importDone = ev.done;
          this.importTotal = ev.total;
        } else {
          this.failed += ev.count;
        }
        this.updateStatus();
        break;
      case 'photos': {
        let added = false;
        for (const p of ev.photos) {
          if (!this.photos.has(p.photo_id)) {
            this.photos.set(p.photo_id, p);
            this.incoming.push(p.photo_id);
            added = true;
          }
        }
        if (added) {
          this.updateStatus();
          this.queueRelayout();
        }
        break;
      }
      case 'import_done':
        this.importing = false;
        this.incoming = [];
        this.loadSheet(ev.sheet);
        if (ev.failed) this.note(`${this.statusEl.textContent}  (Import > Failed files... to see them)`);
        break;
      case 'import_error':
        this.importing = false;
        this.incoming = [];
        this.loadSheet(ev.sheet);
        void this.api.message('error', `The import stopped:\n${ev.error}`);
        break;
      case 'engine_error':
        void this.api.message('error', `Something went wrong: ${ev.message}`);
        break;
    }
    this.markState();
  }

  // layout and drawing

  private shownGroups(): Shown[] {
    const shown: Shown[] = this.groups.map((g) => ({ photo_ids: g.photo_ids, manual: g.manual, incoming: false }));
    if (this.incoming.length) {
      const placed = new Set(this.groups.flatMap((g) => g.photo_ids));
      const fresh = this.incoming.filter((p) => !placed.has(p));
      if (fresh.length) shown.push({ photo_ids: fresh, manual: false, incoming: true });
    }
    return shown;
  }

  private queueRelayout(): void {
    if (this.relayoutQueued) return;
    this.relayoutQueued = true;
    setTimeout(() => {
      this.relayoutQueued = false;
      this.relayout();
    }, 0);
  }

  relayout(): void {
    this.items = [];
    this.pos = new Map();
    this.order = [];
    this.index = new Map();
    this.groupOf = new Map();
    this.shown = this.project === null ? [] : this.shownGroups();
    const width = Math.max(this.sheetEl.clientWidth, TILE + 2 * PAD);
    const cols = Math.max(1, Math.floor((width - PAD) / (TILE + PAD)));
    let y = PAD;
    this.shown.forEach((g, gi) => {
      this.items.push({ y, group: gi, pid: null });
      y += HEADER_H;
      g.photo_ids.forEach((pid, i) => {
        const r = Math.floor(i / cols);
        const c = i % cols;
        const x = PAD + c * (TILE + PAD);
        const ty = y + r * (TILE + PAD);
        this.pos.set(pid, [x, ty]);
        this.index.set(pid, this.order.length);
        this.order.push(pid);
        this.groupOf.set(pid, gi);
        this.items.push({ y: ty, group: gi, pid });
      });
      y += Math.ceil(g.photo_ids.length / cols) * (TILE + PAD) + GROUP_GAP;
    });
    this.width = width;
    this.ys = this.items.map((it) => it.y);
    this.canvas.style.height = `${this.items.length ? y : 0}px`;
    if (this.cursor === null || !this.pos.has(this.cursor)) this.cursor = this.order.length ? this.order[0] : null;
    this.version += 1;
    this.render();
    this.updateDetail();
  }

  private hint(text: string | null): void {
    this.hintEl.textContent = text ?? '';
    this.hintEl.hidden = text === null;
  }

  render(): void {
    if (this.items.length === 0) {
      for (const el of this.live.values()) el.remove();
      this.live.clear();
      if (this.project === null) this.hint(OPEN_HINT);
      else this.hint(this.importing ? 'Importing...' : 'No photos in this folder.');
      return;
    }
    this.hint(null);
    // one screen more above and below, so pictures have loaded before they scroll into view
    const height = this.sheetEl.clientHeight;
    const top = this.sheetEl.scrollTop - height;
    const bottom = this.sheetEl.scrollTop + 2 * height;
    const i0 = bisectLeft(this.ys, top - TILE - PAD);
    const i1 = bisectRight(this.ys, bottom);
    const want = new Set<string>();
    for (let i = i0; i < i1; i++) {
      const it = this.items[i];
      const key = it.pid === null ? `h${it.group}` : `t${it.pid}`;
      want.add(key);
      let el = this.live.get(key);
      if (el === undefined) {
        el = it.pid === null ? this.makeHeader() : this.makeTile(it.pid);
        this.live.set(key, el);
        this.canvas.append(el);
      }
      if (el.dataset.v !== String(this.version)) {
        if (it.pid === null) this.drawHeader(el, it);
        else this.drawTile(el, it.pid, i);
        el.dataset.v = String(this.version);
      }
    }
    for (const [key, el] of this.live) {
      if (!want.has(key)) {
        el.remove();
        this.live.delete(key);
      }
    }
  }

  private makeHeader(): HTMLElement {
    const el = document.createElement('div');
    el.className = 'header';
    return el;
  }

  private drawHeader(el: HTMLElement, it: Item): void {
    const g = this.shown[it.group];
    el.dataset.g = String(it.group);
    el.style.transform = `translate(${PAD}px, ${it.y}px)`;
    el.style.width = `${this.width - 2 * PAD}px`;
    el.classList.toggle('manual', g.manual);
    el.textContent = headerText(g, this.photos, this.keeps);
  }

  private makeTile(pid: string): HTMLElement {
    const el = document.createElement('div');
    el.className = 'tile';
    el.dataset.pid = pid;
    const info = this.photos.get(pid);
    if (info !== undefined) {
      const img = document.createElement('img');
      img.decoding = 'async';
      img.draggable = false;
      img.alt = '';
      const sha = info.sha256;
      img.addEventListener('error', () => {
        // a missing thumbnail is asked for again after the next import or edit
        this.badThumbs.add(sha);
        img.hidden = true;
      });
      img.src = this.thumbUrl(sha);
      el.dataset.round = String(this.thumbRound);
      el.append(img);
    }
    return el;
  }

  private thumbUrl(sha: string): string {
    return `thumbs/${sha}.jpg${this.badThumbs.has(sha) ? `?r=${this.thumbRound}` : ''}`;
  }

  private drawTile(el: HTMLElement, pid: string, i: number): void {
    const [x, y] = this.pos.get(pid)!;
    const info = this.photos.get(pid);
    el.dataset.i = String(this.index.get(pid));
    el.dataset.g = String(this.items[i].group);
    el.style.transform = `translate(${x}px, ${y}px)`;
    el.classList.toggle('close', pid in this.closeCalls);
    el.classList.toggle('cursor', pid === this.cursor);
    el.classList.toggle('kept', this.keeps.has(pid));
    const img = el.querySelector('img');
    if (img !== null && img.hidden && info !== undefined && el.dataset.round !== String(this.thumbRound)) {
      img.hidden = false;
      img.src = this.thumbUrl(info.sha256);
      el.dataset.round = String(this.thumbRound);
    }
    let copies = el.querySelector<HTMLElement>('.copies');
    if (info !== undefined && info.copies > 1) {
      if (copies === null) {
        copies = document.createElement('span');
        copies.className = 'copies';
        el.append(copies);
      }
      copies.textContent = `x${info.copies}`;
    } else {
      copies?.remove();
    }
  }

  // cursor

  setCursor(pid: string | null): void {
    if (pid === null || !this.pos.has(pid)) return;
    const old = this.cursor;
    this.cursor = pid;
    const [, y] = this.pos.get(pid)!;
    const top = this.sheetEl.scrollTop;
    const height = this.sheetEl.clientHeight;
    if (y - HEADER_H < top) this.sheetEl.scrollTop = Math.max(0, y - HEADER_H - PAD);
    else if (y + TILE > top + height) this.sheetEl.scrollTop = y + TILE + PAD - height;
    if (old !== null) this.live.get(`t${old}`)?.classList.remove('cursor');
    this.live.get(`t${pid}`)?.classList.add('cursor');
    this.render();
    this.updateDetail();
  }

  move(step: number): void {
    if (this.cursor === null || !this.pos.has(this.cursor)) return;
    const i = this.index.get(this.cursor)!;
    this.setCursor(this.order[Math.max(0, Math.min(this.order.length - 1, i + step))]);
  }

  moveRow(step: number): void {
    if (this.cursor === null || !this.pos.has(this.cursor)) return;
    const [x, y] = this.pos.get(this.cursor)!;
    const ys = this.order.map((p) => this.pos.get(p)![1]).filter((py) => (py - y) * step > 0);
    if (!ys.length) return;
    const ny = step > 0 ? Math.min(...ys) : Math.max(...ys);
    const row = this.order.filter((p) => this.pos.get(p)![1] === ny);
    let best = row[0];
    for (const p of row) if (Math.abs(this.pos.get(p)![0] - x) < Math.abs(this.pos.get(best)![0] - x)) best = p;
    this.setCursor(best);
  }

  moveGroup(step: number): void {
    if (this.cursor === null || !this.groupOf.has(this.cursor)) return;
    const gi = Math.max(0, Math.min(this.shown.length - 1, this.groupOf.get(this.cursor)! + step));
    this.setCursor(this.shown[gi].photo_ids[0]);
  }

  moveTo(index: number): void {
    if (this.order.length) this.setCursor(this.order.at(index)!);
  }

  // the photos of the group a photo is shown in, in order; null when it is not on the sheet
  groupFor(pid: string): string[] | null {
    const gi = this.groupOf.get(pid);
    return gi === undefined ? null : [...this.shown[gi].photo_ids];
  }

  // editing

  private editable(): boolean {
    if (this.project === null || this.cursor === null) return false;
    if (this.importing) {
      this.note(BUSY_EDIT);
      return false;
    }
    return true;
  }

  async split(): Promise<void> {
    if (!this.editable()) return;
    await this.settle(await this.call('split', { photo_id: this.cursor! }), (s) => this.loadSheet(s));
  }

  async merge(): Promise<void> {
    if (!this.editable()) return;
    const gi = this.groupOf.get(this.cursor!) ?? 0;
    if (gi === 0) {
      this.api.beep();
      return;
    }
    const above = this.shown[gi - 1].photo_ids[0];
    await this.settle(await this.call('merge', { photo_ids: [this.cursor!, above] }), (s) => this.loadSheet(s));
  }

  // keep marks: allowed during an import, they do not depend on the groups
  async toggleKeep(pid: string | null = this.cursor): Promise<void> {
    if (this.project === null || pid === null) return;
    const r = await this.call('keep', { photo_id: pid, kept: !this.keeps.has(pid) });
    await this.settle(r, (k) => this.setKept(k.kept));
  }

  private setKept(kept: Record<string, boolean>): void {
    for (const [pid, on] of Object.entries(kept)) {
      if (on) this.keeps.add(pid);
      else this.keeps.delete(pid);
    }
    this.version += 1;
    this.render();
    this.updateStatus();
    this.changed();
  }

  async undo(redo = false): Promise<void> {
    if (this.project === null) return;
    const r = await this.call(redo ? 'redo' : 'undo', {});
    await this.settle(r, (e) => this.edited(e, redo ? 'Redone' : 'Undone'));
  }

  private edited(e: Edited, verb: string): void {
    if (e.sheet !== null) this.loadSheet(e.sheet);
    else this.setKept(e.kept);
    // the cursor goes to the photo the change was about, unless it is on one of them already
    const here = e.photo_ids.filter((p) => this.index.has(p)).sort((a, b) => this.index.get(a)! - this.index.get(b)!);
    if (here.length && (this.cursor === null || !here.includes(this.cursor))) this.setCursor(here[0]);
    this.note(`${verb}: ${e.what}`);
  }

  async exportKeepers(): Promise<void> {
    if (this.project === null) return;
    const r = await this.call('export', {});
    if (!r.ok) {
      await this.settle(r, () => undefined);
      return;
    }
    const x = r.result;
    const name = x.file.split(/[\\/]/).pop()!;
    const n = x.missing.length;
    let text = `${x.rows} kept photo${x.rows === 1 ? '' : 's'} written to ${name}, in the project's exports folder.`;
    if (n) {
      const list = x.missing.slice(0, 10).join('\n') + (n > 10 ? `\n... and ${n - 10} more` : '');
      text += `\n\n${n} of them ${n === 1 ? 'was' : 'were'} not found on disk, so the file marks ${n === 1 ? 'it' : 'them'} `
        + `missing, at the path last seen:\n${list}`;
    }
    this.note(`Exported ${x.rows} keeper${x.rows === 1 ? '' : 's'} to ${name}`);
    const pick = await this.api.choose(n ? 'warning' : 'info', text, ['Show in folder', 'OK']);
    if (pick === 0) await this.api.showFile(x.file);
  }

  nextCloseCall(): void {
    if (!this.order.length) return;
    const start = this.cursor !== null && this.index.has(this.cursor) ? this.index.get(this.cursor)! : -1;
    const n = this.order.length;
    for (let k = 1; k <= n; k++) {
      const pid = this.order[(start + k) % n];
      if (pid in this.closeCalls) {
        this.setCursor(pid);
        return;
      }
    }
    this.api.beep();
  }

  async regroup(method?: Method): Promise<void> {
    const r = await this.call('regroup', method === undefined ? {} : { method });
    await this.settle(r, (s) => {
      if (method !== undefined) this.method = method;
      if (s !== null) this.loadSheet(s);
    });
  }

  // status

  note(text: string): void {
    this.statusEl.textContent = text;
  }

  updateStatus(): void {
    if (this.project === null) {
      this.statusEl.textContent = '';
    } else {
      this.statusEl.textContent = statusText({
        importing: this.importing,
        importStage: this.importStage,
        importDone: this.importDone,
        importTotal: this.importTotal,
        photos: this.photos.size,
        incoming: this.incoming.length > 0,
        groups: this.groups.length,
        closeCalls: Object.keys(this.closeCalls).length,
        failed: this.failed,
        kept: this.keeps.size,
        lookModel: this.lookModel,
      });
    }
    this.updateDetail();
    this.markState();
  }

  updateDetail(): void {
    const info = this.cursor === null ? undefined : this.photos.get(this.cursor);
    this.detailEl.textContent = info === undefined
      ? ''
      : detailText(info, this.members[info.photo_id], this.closeCalls[info.photo_id]);
  }
}
