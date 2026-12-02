// messages between the window and the engine (second_shooter/engine.py), and the api the preload gives the page

export type Method = 'time' | 'time+phash';

export interface PhotoInfo {
  photo_id: string;
  sha256: string;
  path: string;
  copies: number;
  when: string;
  camera: string;
}

export interface Member {
  reason: string;
  gap_s: number | null;
  bits_prev: number | null;
  bits_first: number | null;
}

export interface SheetGroup {
  photo_ids: string[];
  manual: boolean;
}

export interface Sheet {
  photos: PhotoInfo[];
  members: Record<string, Member>;
  close_calls: Record<string, string>;
  groups: SheetGroup[];
  method: Method;
}

export interface ProjectInfo {
  folder: string;
  thumbs: string;
  name: string;
  source: string;
  source_missing: boolean;
}

export interface Opened {
  project: ProjectInfo;
  failed: number;
  importing: boolean;
  sheet: Sheet;
}

export interface FailedFile {
  rel_path: string;
  error: string;
}

export interface CameraRow {
  camera_id: number;
  name: string;
  photos: number;
  clock: string;
  joined_to: number | null;
}

// request name -> [arguments, result]
export interface Commands {
  open: [{ folder: string }, Opened];
  create: [{ folder: string; source: string }, Opened];
  sheet: [Record<string, never>, Sheet];
  rescan: [Record<string, never>, { started: boolean }];
  stop: [Record<string, never>, Record<string, never>];
  failed: [Record<string, never>, FailedFile[]];
  split: [{ photo_id: string }, Sheet];
  merge: [{ photo_ids: string[] }, Sheet];
  regroup: [{ method?: Method }, Sheet | null];
  cameras: [Record<string, never>, CameraRow[]];
  apply_cameras: [{ joins: Record<string, number | null>; clocks: Record<string, string> }, Sheet];
}

export type Command = keyof Commands;

export const COMMANDS: readonly Command[] = [
  'open', 'create', 'sheet', 'rescan', 'stop', 'failed', 'split', 'merge', 'regroup', 'cameras', 'apply_cameras',
];

// how the window shows a refusal: project, error, bug and engine as an error box, info as a message box,
// busy on the status line, bell as a beep, none not at all
export interface EngineError {
  kind: 'project' | 'error' | 'bug' | 'engine' | 'info' | 'busy' | 'bell' | 'none';
  message: string;
  has_project?: boolean;
}

export type Reply<T> = { ok: true; result: T } | { ok: false; error: EngineError };

export type EngineEvent =
  | { event: 'import'; kind: 'start'; total: number }
  | { event: 'import'; kind: 'progress'; done: number; total: number }
  | { event: 'import'; kind: 'failed'; count: number }
  | { event: 'photos'; photos: PhotoInfo[] }
  | { event: 'import_done'; failed: number; sheet: Sheet }
  | { event: 'import_error'; error: string; sheet: Sheet }
  | { event: 'engine_error'; message: string };

export type MenuAction =
  | 'new' | 'open'
  | 'rescan' | 'stop' | 'failed'
  | 'split' | 'merge' | 'next' | 'method:time' | 'method:time+phash' | 'regroup'
  | 'cameras';

export type MessageType = 'error' | 'warning' | 'info';

export interface ShooterApi {
  engine<C extends Command>(cmd: C, args: Commands[C][0]): Promise<Reply<Commands[C][1]>>;
  onEvent(fn: (e: EngineEvent) => void): void;
  onMenu(fn: (a: MenuAction) => void): void;
  pickFolder(title: string, near?: string): Promise<string | null>;
  message(type: MessageType, text: string): Promise<void>;
  beep(): void;
  initialProject(): Promise<string | null>;
}
