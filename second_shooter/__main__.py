"""start the app.

    python -m second_shooter                    # empty window: Project > New... or Open...
    python -m second_shooter D:/path/project    # open a project folder
    python -m second_shooter --demo FOLDER      # make a generated shoot in FOLDER and open it
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import synthetic
from .project import DB_NAME, Project, ProjectError


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m second_shooter", description="Second Shooter")
    ap.add_argument("project", nargs="?", type=Path, help="project folder to open")
    ap.add_argument("--demo", type=Path, metavar="FOLDER",
                    help="make a generated shoot in FOLDER/photos with its project in FOLDER/project, then open it")
    args = ap.parse_args(argv)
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
    from .gui import run

    run(folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
