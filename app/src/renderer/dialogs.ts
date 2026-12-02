// the two dialogs: files that could not be read, and the cameras' clock fixes and joins

import type { CameraRow } from '../shared/protocol.js';
import type { ContactSheet } from './sheet.js';

function byId<T extends HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

export function dialogOpen(): boolean {
  return document.querySelector('dialog[open]') !== null;
}

export function closeDialogs(): void {
  for (const d of document.querySelectorAll<HTMLDialogElement>('dialog[open]')) d.close();
}

export async function showFailed(sheet: ContactSheet): Promise<void> {
  if (sheet.project === null) return;
  const r = await sheet.call('failed', {});
  await sheet.settle(r, (rows) => {
    byId('failed-list').textContent = rows.map((f) => `${f.rel_path}    ${f.error}`).join('\n') || 'None.';
    byId<HTMLDialogElement>('failed-dialog').showModal();
  });
}

export async function showCameras(sheet: ContactSheet): Promise<void> {
  if (sheet.project === null) return;
  const r = await sheet.call('cameras', {});
  await sheet.settle(r, (cams) => fillCameras(sheet, cams));
}

function fillCameras(sheet: ContactSheet, cams: CameraRow[]): void {
  const dlg = byId<HTMLDialogElement>('cameras-dialog');
  const body = byId<HTMLTableSectionElement>('cameras-rows');
  body.replaceChildren();
  const own = new Map(cams.map((c) => [c.camera_id, c.clock]));
  const clocks = new Map<number, HTMLInputElement>();
  const boxes = new Map<number, HTMLSelectElement>();

  // a joined camera shows the clock fix of the camera it is joined to, greyed out
  const follow = (cid: number): void => {
    const target = boxes.get(cid)!.value;
    const entry = clocks.get(cid)!;
    if (target === '') {
      entry.disabled = false;
      entry.value = own.get(cid)!;
    } else {
      entry.disabled = true;
      entry.value = clocks.get(Number(target))?.value ?? own.get(Number(target)) ?? '';
    }
  };

  for (const cam of cams) {
    const cid = cam.camera_id;
    const tr = document.createElement('tr');
    tr.dataset.camera = String(cid);
    const name = document.createElement('td');
    name.className = 'name';
    name.textContent = cam.name;
    const count = document.createElement('td');
    count.textContent = `${cam.photos} photos`;
    const entry = document.createElement('input');
    entry.type = 'text';
    entry.className = 'clock';
    entry.size = 12;
    entry.value = cam.clock;
    entry.addEventListener('input', () => {
      for (const [c, box] of boxes) if (box.value !== '') follow(c);
    });
    const box = document.createElement('select');
    box.className = 'same';
    box.append(new Option('—', ''));
    for (const other of cams) {
      if (other.camera_id !== cid) box.append(new Option(other.name, String(other.camera_id)));
    }
    box.value = cam.joined_to !== null && own.has(cam.joined_to) ? String(cam.joined_to) : '';
    box.addEventListener('change', () => follow(cid));
    clocks.set(cid, entry);
    boxes.set(cid, box);
    const tdClock = document.createElement('td');
    tdClock.append(entry);
    const tdBox = document.createElement('td');
    tdBox.append(box);
    tr.append(name, count, tdClock, tdBox);
    body.append(tr);
  }
  for (const cid of boxes.keys()) follow(cid);

  byId<HTMLButtonElement>('cameras-apply').onclick = async () => {
    const joins: Record<string, number | null> = {};
    const typed: Record<string, string> = {};
    for (const [cid, box] of boxes) {
      joins[cid] = box.value === '' ? null : Number(box.value);
      typed[cid] = clocks.get(cid)!.value;
    }
    const reply = await sheet.call('apply_cameras', { joins, clocks: typed });
    await sheet.settle(reply, (s) => {
      dlg.close();
      sheet.loadSheet(s);
    });
  };
  byId<HTMLButtonElement>('cameras-close').onclick = () => dlg.close();
  dlg.showModal();
}
