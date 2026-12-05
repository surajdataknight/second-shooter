// the words on the sheet: group headers, the status line and the detail line

import type { Member, PhotoInfo } from '../shared/protocol.js';

export const SEP = '   ·   ';

export const REASONS: Record<string, string> = {
  start: 'first photo of its camera',
  joined: 'joined',
  gap: 'new group: gap',
  span: 'new group: span limit',
  bits_prev: 'new group: looks different from the previous photo',
  bits_first: "new group: looks different from the group's first photo",
  look_prev: 'new group: looks different from the previous photo',
  look_first: "new group: looks different from the group's first photo",
  no_time: 'a group of its own',
};

export interface Shown {
  photo_ids: string[];
  manual: boolean;
  incoming: boolean;
}

export function headerText(g: Shown, photos: Map<string, PhotoInfo>, keeps: Set<string>): string {
  if (g.incoming) return `Importing: ${g.photo_ids.length} new photos (grouped when the import ends)`;
  const infos = g.photo_ids.map((p) => photos.get(p)).filter((i): i is PhotoInfo => i !== undefined);
  const cams = [...new Set(infos.map((i) => i.camera))].sort();
  const when = infos.find((i) => i.when !== 'no capture time')?.when ?? 'no capture time';
  const n = g.photo_ids.length;
  const parts = [`${n} photo${n !== 1 ? 's' : ''}`, when, cams.join(' + ')];
  const kept = g.photo_ids.filter((p) => keeps.has(p)).length;
  if (kept) parts.push(`${kept} kept`);
  if (g.manual) parts.push('set by you');
  return parts.join(SEP);
}

export interface Counts {
  importing: boolean;
  importStage: 'files' | 'looks';
  importDone: number;
  importTotal: number;
  photos: number;
  incoming: boolean;
  groups: number;
  closeCalls: number;
  failed: number;
  kept: number;
  lookModel: boolean;
}

export function statusText(c: Counts): string {
  const parts: string[] = [];
  if (c.importing) {
    const doing = c.importStage === 'looks' ? 'Comparing looks' : 'Importing';
    parts.push(`${doing} ${c.importDone} / ${c.importTotal}`);
  }
  parts.push(`${c.photos} photos`);
  if (!c.incoming) {
    parts.push(`${c.groups} groups`);
    parts.push(`${c.closeCalls} close call${c.closeCalls === 1 ? '' : 's'} (N)`);
  }
  if (c.kept) parts.push(`${c.kept} kept (Ctrl+E exports them)`);
  if (c.failed) parts.push(`${c.failed} could not be read`);
  if (!c.lookModel) parts.push('look model not installed: .\\.venv\\Scripts\\python -m second_shooter --get-model');
  return parts.join(SEP);
}

export function detailText(info: PhotoInfo, member: Member | undefined, closeCall: string | undefined): string {
  const parts = [info.path, info.when, info.camera];
  if (member !== undefined) {
    let text = REASONS[member.reason] ?? member.reason;
    if (member.gap_s !== null) {
      const look = member.look_prev !== null && member.look_first !== null
        ? `similarity ${member.look_prev.toFixed(2)}/${member.look_first.toFixed(2)}`
        : `look ${member.bits_prev}/${member.bits_first} bits`;
      text += ` (gap ${member.gap_s.toFixed(2)} s, ${look})`;
    }
    parts.push(text);
  }
  if (closeCall !== undefined) parts.push(`close call: ${closeCall}`);
  return parts.join(SEP);
}
