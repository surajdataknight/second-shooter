// the python engine as a child process: one json object per line on its stdin and stdout

import { spawn, type ChildProcess } from 'node:child_process';
import { EventEmitter } from 'node:events';
import type { EngineError, EngineEvent, Reply } from '../shared/protocol.js';

const STDERR_TAIL = 40;

interface Incoming {
  id?: unknown;
  result?: unknown;
  error?: EngineError;
  event?: unknown;
}

export interface EngineCommand {
  file: string;
  args: string[];
  cwd: string;
}

export class Engine extends EventEmitter {
  private proc: ChildProcess | null = null;
  private next = 0;
  private waiting = new Map<number, (r: Reply<unknown>) => void>();
  private buffer = '';
  private tail: string[] = [];
  private closing = false;
  exited: Promise<number | null>;
  private markExited!: (code: number | null) => void;

  constructor(private command: EngineCommand) {
    super();
    this.exited = new Promise((resolve) => (this.markExited = resolve));
  }

  get pid(): number | undefined {
    return this.proc?.pid;
  }

  get stderrTail(): string {
    return this.tail.join('\n');
  }

  start(): void {
    const proc = spawn(this.command.file, this.command.args, {
      cwd: this.command.cwd,
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
    });
    this.proc = proc;
    proc.stdout!.setEncoding('utf8');
    proc.stdout!.on('data', (chunk: string) => this.read(chunk));
    proc.stderr!.setEncoding('utf8');
    proc.stderr!.on('data', (chunk: string) => {
      process.stderr.write(chunk);
      this.tail.push(...chunk.split(/\r?\n/).filter((l) => l));
      this.tail.splice(0, Math.max(0, this.tail.length - STDERR_TAIL));
    });
    // a write after the engine has gone must not take the window down
    proc.stdin!.on('error', () => undefined);
    proc.on('error', (err) => {
      this.tail.push(String(err));
      this.finish(null);
    });
    proc.on('exit', (code) => this.finish(code));
  }

  private finish(code: number | null): void {
    if (this.proc === null) return;
    this.proc = null;
    for (const resolve of this.waiting.values()) {
      resolve({ ok: false, error: { kind: 'engine', message: 'the engine has stopped' } });
    }
    this.waiting.clear();
    this.markExited(code);
    if (!this.closing) this.emit('crash', code);
  }

  private read(chunk: string): void {
    this.buffer += chunk;
    let i: number;
    while ((i = this.buffer.indexOf('\n')) >= 0) {
      const line = this.buffer.slice(0, i).trim();
      this.buffer = this.buffer.slice(i + 1);
      if (!line) continue;
      let msg: Incoming;
      try {
        msg = JSON.parse(line);
      } catch {
        process.stderr.write(`window: not a message from the engine: ${line.slice(0, 200)}\n`);
        continue;
      }
      if (typeof msg.id === 'number') {
        const resolve = this.waiting.get(msg.id);
        this.waiting.delete(msg.id);
        if (resolve === undefined) continue;
        resolve(msg.error !== undefined ? { ok: false, error: msg.error } : { ok: true, result: msg.result });
      } else if (typeof msg.event === 'string') {
        this.emit('event', msg as unknown as EngineEvent);
      }
    }
  }

  request<T>(cmd: string, args: unknown): Promise<Reply<T>> {
    const proc = this.proc;
    if (proc === null || this.closing) {
      return Promise.resolve({ ok: false, error: { kind: 'engine', message: 'the engine has stopped' } });
    }
    const id = ++this.next;
    return new Promise((resolve) => {
      this.waiting.set(id, resolve as (r: Reply<unknown>) => void);
      proc.stdin!.write(JSON.stringify({ id, cmd, args }) + '\n');
    });
  }

  // closing stdin tells the engine to stop its import and let go of the project; it is ended if it takes too long
  async close(timeoutMs: number): Promise<number | null> {
    const proc = this.proc;
    this.closing = true;
    if (proc === null) return this.exited;
    proc.stdin!.end();
    const timer = setTimeout(() => proc.kill(), timeoutMs);
    const code = await this.exited;
    clearTimeout(timer);
    return code;
  }
}
