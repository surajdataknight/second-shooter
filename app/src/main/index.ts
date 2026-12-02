// the window's entry point; started by `python -m second_shooter`, which passes the python to run the engine with

import { app } from 'electron';
import path from 'node:path';
import { APP_ROOT, registerScheme, start } from './app.js';

function arg(name: string): string | null {
  const prefix = `--${name}=`;
  const found = process.argv.find((a) => a.startsWith(prefix));
  return found === undefined ? null : found.slice(prefix.length);
}

registerScheme();
const python = arg('python');
if (python === null) {
  process.stderr.write('start the window with: python -m second_shooter\n');
  app.exit(2);
} else {
  start({
    engine: { file: python, args: ['-u', '-m', 'second_shooter.engine'], cwd: path.dirname(APP_ROOT) },
    project: arg('project'),
  }).catch((err: unknown) => {
    process.stderr.write(`${err instanceof Error ? err.stack : String(err)}\n`);
    app.exit(1);
  });
}
