"""start the app: the window (electron, in app/) with this python as its engine.

    python -m second_shooter                    # empty window: Project > New... or Open...
    python -m second_shooter D:/path/project    # open a project folder
    python -m second_shooter --demo FOLDER      # make a generated shoot in FOLDER and open it
    python -m second_shooter --get-model        # download the look model once (about 88 MB), then stay offline
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import looks, synthetic
from .project import DB_NAME, Project, ProjectError

APP = Path(__file__).resolve().parent.parent / "app"
INSTALL_HINT = "the window is not installed: in PowerShell run  cd app; npm ci  (it fetches electron and builds the window)"
BUILD_HINT = "the window's code changed since it was built: in PowerShell run  cd app; npm run build"


class WindowMissing(Exception):
    pass


def electron_path(app: Path | None = None) -> Path:
    """the electron program the app's npm install fetched (node_modules/electron/path.txt names it)."""
    package = (app or APP) / "node_modules" / "electron"
    try:
        exe = package / "dist" / (package / "path.txt").read_text(encoding="utf-8").strip()
    except OSError:
        raise WindowMissing(INSTALL_HINT) from None
    if not exe.is_file():
        raise WindowMissing(INSTALL_HINT)
    return exe


def check_build(app: Path | None = None) -> None:
    """the built window must be newer than its typescript."""
    app = app or APP
    entry = app / "build" / "src" / "main" / "index.js"
    if not entry.is_file():
        raise WindowMissing(INSTALL_HINT)
    built = min(p.stat().st_mtime for p in (app / "build").rglob("*.js"))
    sources = [p.stat().st_mtime for p in (app / "src").rglob("*.ts")]
    sources += [p.stat().st_mtime for p in app.glob("tsconfig*.json")]
    if sources and max(sources) > built:
        raise WindowMissing(BUILD_HINT)


def window_command(project: Path | None, app: Path | None = None) -> list[str]:
    app = app or APP
    exe = electron_path(app)
    check_build(app)
    cmd = [str(exe), str(app), f"--python={sys.executable}"]
    if project is not None:
        cmd.append(f"--project={Path(project).resolve()}")
    return cmd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m second_shooter", description="Second Shooter")
    ap.add_argument("project", nargs="?", type=Path, help="project folder to open")
    ap.add_argument("--demo", type=Path, metavar="FOLDER",
                    help="make a generated shoot in FOLDER/photos with its project in FOLDER/project, then open it")
    ap.add_argument("--get-model", action="store_true",
                    help="download the look model (DINOv2, about 88 MB) once, check it, and exit")
    args = ap.parse_args(argv)
    if args.get_model:
        return get_model()
    try:
        electron_path()
        check_build()
    except WindowMissing as e:
        print(e, file=sys.stderr)
        return 1
    folder = args.project
    if args.demo is not None:
        folder = args.demo / "project"
        if not (folder / DB_NAME).exists():
            try:
                shoot = synthetic.make_shoot(args.demo / "photos")
                Project.create(folder, shoot.root).close()
            except ProjectError as e:
                print(f"cannot make the demo: {e}", file=sys.stderr)
                return 1
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)  # set, it would make electron run as plain node
    return subprocess.call(window_command(folder), env=env)


def get_model() -> int:
    print(f"look model {looks.REPO} at revision {looks.REVISION}")
    print(f"into {looks.model_dir()}")
    try:
        looks.fetch()
    except looks.FetchError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    print("done: new projects group by time and look (DINOv2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
