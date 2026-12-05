// the compare view: two photos of one group side by side, read from the original files. the left one is the
// favourite. keys: right / left step the right side through the group (round, skipping the left photo), up makes
// the right photo the favourite and moves the right side on, z switches between fit and 100% (one photo pixel per
// screen pixel) at the mouse, 1 / 2 keep or unkeep a side, esc goes back to the sheet with the cursor on the
// favourite. a click zooms at the spot clicked; a drag pans both sides to the same spot in each photo, shift+drag
// one side alone. the photo the right side steps to next is read ahead, so a step shows at once; at most three
// photos are held.

import type { ContactSheet } from './sheet.js';

const DRAG_PX = 4;
export const HELP = 'Compare:  ← → step   ↑ make favourite   Z or click: fit / 100%   drag: pan   1 / 2 keep   Esc back';

interface Side {
  pane: HTMLElement;
  cap: HTMLElement;
  pid: string | null;
  img: HTMLImageElement | null;
  // the photo spot (0-1 across, 0-1 down) at the middle of the pane, at 100%
  cx: number;
  cy: number;
  token: number;
}

interface Geometry {
  W: number;
  H: number;
  w: number;
  h: number;
  left: number;
  top: number;
}

interface Drag {
  side: number;
  x0: number;
  y0: number;
  x: number;
  y: number;
  moved: boolean;
  alone: boolean;
}

function load(pid: string): Promise<HTMLImageElement> {
  const img = new Image();
  img.decoding = 'async';
  img.draggable = false;
  img.alt = '';
  img.src = `photo/${pid}`;
  // a file that cannot be read shows as not found
  return img.decode().then(() => img, () => img);
}

function clampSpot(c: number, view: number, size: number): number {
  if (size <= view) return 0.5;
  const half = view / 2 / size;
  return Math.min(1 - half, Math.max(half, c));
}

export class Compare {
  isOpen = false;
  private group: string[] = [];
  private full = false;
  private sides: [Side, Side];
  private ahead: { pid: string; ready: Promise<HTMLImageElement> } | null = null;
  private dir = 1;
  private mouse: { side: number; x: number; y: number } | null = null;
  private drag: Drag | null = null;

  constructor(private root: HTMLElement, private sheet: ContactSheet, private beep: () => void) {
    const side = (id: string): Side => {
      const pane = root.querySelector<HTMLElement>(`#${id}`)!;
      return { pane, cap: pane.querySelector<HTMLElement>('.cap')!, pid: null, img: null, cx: 0.5, cy: 0.5, token: 0 };
    };
    this.sides = [side('pane-left'), side('pane-right')];
    new ResizeObserver(() => this.placeAll()).observe(root);
    this.sides.forEach((s, i) => {
      s.pane.addEventListener('mousedown', (e) => this.down(e, i));
      s.pane.addEventListener('mousemove', (e) => (this.mouse = { side: i, ...this.local(e, i) }));
      s.pane.addEventListener('mouseleave', () => (this.mouse = null));
    });
    window.addEventListener('mousemove', (e) => this.moveDrag(e));
    window.addEventListener('mouseup', (e) => this.up(e));
  }

  // opening and closing

  open(pid: string | null): void {
    const group = pid === null ? null : this.sheet.groupFor(pid);
    if (pid === null || group === null) {
      this.beep();
      return;
    }
    this.group = group;
    this.full = false;
    this.isOpen = true;
    this.root.hidden = false;
    document.body.dataset.view = 'compare';
    this.ahead = null;
    this.dir = 1;
    this.show(0, pid);
    this.show(1, this.next(pid, 1));
    this.sheet.note(HELP);
  }

  close(toSheet = true): void {
    if (!this.isOpen) return;
    const favourite = this.sides[0].pid;
    this.isOpen = false;
    this.root.hidden = true;
    document.body.dataset.view = 'sheet';
    for (const s of this.sides) {
      s.token += 1;
      s.img?.remove();
      s.img = null;
      s.pid = null;
      delete s.pane.dataset.pid;
      delete s.pane.dataset.loaded;
    }
    this.ahead = null;
    this.drag = null;
    if (toSheet) {
      if (favourite !== null) this.sheet.setCursor(favourite);
      this.sheet.updateStatus();
    }
  }

  // the groups or keep marks changed: follow the favourite's group, or close when it is no longer on the sheet
  refresh(): void {
    if (!this.isOpen) return;
    const left = this.sides[0].pid!;
    const group = this.sheet.groupFor(left);
    if (group === null) {
      this.close(false);
      return;
    }
    this.group = group;
    const right = this.sides[1].pid;
    if (right === null || !group.includes(right)) this.show(1, this.next(left, 1));
    this.caption(0);
    this.caption(1);
  }

  // keys; false when the key is not the compare view's

  key(name: string): boolean {
    const keys: Record<string, () => void> = {
      ArrowRight: () => this.step(1),
      ArrowLeft: () => this.step(-1),
      ArrowUp: () => this.promote(),
      z: () => this.zoomAtMouse(),
      1: () => void this.keep(0),
      2: () => void this.keep(1),
      Escape: () => this.close(),
    };
    const fn = keys[name];
    if (fn === undefined) return false;
    fn();
    return true;
  }

  async keep(side: number): Promise<void> {
    const pid = this.sides[side].pid;
    if (pid === null) this.beep();
    else await this.sheet.toggleKeep(pid);
  }

  // the next photo of the group from one, round the group, skipping the favourite and the photo itself
  private next(from: string, step: number): string | null {
    const n = this.group.length;
    const left = this.sides[0].pid;
    const i = Math.max(0, this.group.indexOf(from));
    for (let k = 1; k < n; k++) {
      const p = this.group[(((i + step * k) % n) + n) % n];
      if (p !== left && p !== from) return p;
    }
    return null;
  }

  private step(dir: number): void {
    const right = this.sides[1].pid;
    const to = right === null ? null : this.next(right, dir);
    if (to === null) {
      this.beep();
      return;
    }
    this.dir = dir;
    this.show(1, to);
  }

  private promote(): void {
    const [l, r] = this.sides;
    if (r.pid === null) {
      this.beep();
      return;
    }
    // the right photo moves over as it is, already read
    l.token += 1;
    r.token += 1;
    l.img?.remove();
    [l.pid, l.img, l.cx, l.cy] = [r.pid, r.img, r.cx, r.cy];
    r.img = null;
    l.pane.dataset.pid = l.pid!;
    l.pane.dataset.loaded = r.pane.dataset.loaded ?? 'no';
    if (l.img !== null) l.pane.prepend(l.img);
    this.place(0);
    this.caption(0);
    this.sheet.setCursor(l.pid);
    this.dir = 1;
    this.show(1, this.next(l.pid!, 1));
    this.sheet.note(HELP);
  }

  private show(i: number, pid: string | null): void {
    const s = this.sides[i];
    s.token += 1;
    const token = s.token;
    s.pid = pid;
    s.pane.hidden = i === 1 && pid === null;
    this.caption(i);
    if (pid === null) {
      s.img?.remove();
      s.img = null;
      delete s.pane.dataset.pid;
      delete s.pane.dataset.loaded;
      return;
    }
    if (i === 0) this.sheet.setCursor(pid);
    s.pane.dataset.pid = pid;
    s.pane.dataset.loaded = 'no';
    const ready = this.ahead?.pid === pid ? this.ahead.ready : load(pid);
    if (this.ahead?.pid === pid) this.ahead = null;
    void ready.then((img) => {
      if (token !== s.token || !this.isOpen) return;
      s.img?.remove();
      s.img = img;
      s.pane.prepend(img);
      s.pane.dataset.loaded = img.naturalWidth > 0 ? 'yes' : 'failed';
      this.place(i);
      if (i === 1) this.readAhead();
    });
  }

  private readAhead(): void {
    const right = this.sides[1].pid;
    const p = right === null ? null : this.next(right, this.dir);
    if (p !== null && this.ahead?.pid !== p) this.ahead = { pid: p, ready: load(p) };
  }

  private caption(i: number): void {
    const s = this.sides[i];
    const kept = s.pid !== null && this.sheet.keeps.has(s.pid);
    s.pane.classList.toggle('kept', kept);
    if (s.pid === null) {
      s.cap.textContent = '';
      return;
    }
    const info = this.sheet.photos.get(s.pid);
    const parts = [
      i === 0 ? '1  favourite' : '2', `${this.group.indexOf(s.pid) + 1} / ${this.group.length}`, info?.path ?? s.pid,
    ];
    if (kept) parts.push('kept');
    s.cap.textContent = parts.join('   ·   ');
  }

  // where the photo sits in its pane, at fit or at 100%
  private geometry(i: number, full: boolean): Geometry | null {
    const s = this.sides[i];
    const img = s.img;
    if (img === null || !img.naturalWidth) return null;
    const W = s.pane.clientWidth;
    const H = s.pane.clientHeight;
    const dpr = window.devicePixelRatio || 1;
    const nw = img.naturalWidth / dpr;
    const nh = img.naturalHeight / dpr;
    let w: number, h: number, left: number, top: number;
    if (full) {
      w = nw;
      h = nh;
      s.cx = clampSpot(s.cx, W, w);
      s.cy = clampSpot(s.cy, H, h);
      left = W / 2 - s.cx * w;
      top = H / 2 - s.cy * h;
    } else {
      const k = Math.min(1, W / nw, H / nh);
      w = nw * k;
      h = nh * k;
      left = (W - w) / 2;
      top = (H - h) / 2;
    }
    // on whole screen pixels, so that 100% stays one photo pixel per screen pixel
    return { W, H, w, h, left: Math.round(left * dpr) / dpr, top: Math.round(top * dpr) / dpr };
  }

  private place(i: number): void {
    const s = this.sides[i];
    s.pane.classList.toggle('full', this.full);
    const g = this.geometry(i, this.full);
    if (g === null || s.img === null) return;
    s.img.style.width = `${g.w}px`;
    s.img.style.height = `${g.h}px`;
    s.img.style.transform = `translate(${g.left}px, ${g.top}px)`;
  }

  private placeAll(): void {
    if (!this.isOpen) return;
    this.place(0);
    this.place(1);
  }

  // zoom and pan

  private local(e: MouseEvent, i: number): { x: number; y: number } {
    const b = this.sides[i].pane.getBoundingClientRect();
    return { x: e.clientX - b.left, y: e.clientY - b.top };
  }

  private zoomAtMouse(): void {
    if (this.mouse !== null) this.zoomAt(this.mouse.side, this.mouse.x, this.mouse.y);
    else {
      const p = this.sides[0].pane;
      this.zoomAt(0, p.clientWidth / 2, p.clientHeight / 2);
    }
  }

  // to 100% with the photo spot under the mouse kept there, on both sides; or back to fit
  private zoomAt(i: number, x: number, y: number): void {
    if (this.full) {
      this.full = false;
      this.placeAll();
      return;
    }
    const g = this.geometry(i, false);
    if (g === null) return;
    const u = Math.min(1, Math.max(0, (x - g.left) / g.w));
    const v = Math.min(1, Math.max(0, (y - g.top) / g.h));
    this.full = true;
    this.sides.forEach((s, j) => {
      const img = s.img;
      if (img === null || !img.naturalWidth) return;
      const dpr = window.devicePixelRatio || 1;
      s.cx = u - (x - s.pane.clientWidth / 2) / (img.naturalWidth / dpr);
      s.cy = v - (y - s.pane.clientHeight / 2) / (img.naturalHeight / dpr);
      this.place(j);
    });
  }

  private down(e: MouseEvent, i: number): void {
    if (e.button !== 0) return;
    e.preventDefault();
    this.drag = { side: i, x0: e.clientX, y0: e.clientY, x: e.clientX, y: e.clientY, moved: false, alone: e.shiftKey };
  }

  private moveDrag(e: MouseEvent): void {
    const d = this.drag;
    if (d === null) return;
    if (!d.moved && Math.hypot(e.clientX - d.x0, e.clientY - d.y0) < DRAG_PX) return;
    if (!d.moved) {
      d.moved = true;
      this.sides[d.side].pane.classList.add('dragging');
    }
    const dx = e.clientX - d.x;
    const dy = e.clientY - d.y;
    d.x = e.clientX;
    d.y = e.clientY;
    const g = this.full ? this.geometry(d.side, true) : null;
    if (g === null) return;
    // the same spot in each photo: moved by the share of the dragged photo, not by screen pixels
    const du = dx / g.w;
    const dv = dy / g.h;
    this.sides.forEach((s, j) => {
      if (d.alone && j !== d.side) return;
      s.cx -= du;
      s.cy -= dv;
      this.place(j);
    });
  }

  private up(e: MouseEvent): void {
    const d = this.drag;
    if (d === null) return;
    this.drag = null;
    this.sides[d.side].pane.classList.remove('dragging');
    if (!d.moved) {
      const p = this.local(e, d.side);
      this.zoomAt(d.side, p.x, p.y);
    }
  }
}
