"""compare time-only grouping with time plus a look check (perceptual hash; the dinov2 model when it is
installed) on the generated, labeled shoot.

    python -m second_shooter.evaluate            # starting settings: 2 s gap, 6 s span, 10 bits, similarity 0.5
    python -m second_shooter.evaluate --sweep    # gaps 1, 2, 3 s and 6, 10, 14 bits

these are software checks on drawn scenes, not accuracy on real shoots.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from . import grouping, looks, synthetic
from .grouping import LOOK_METHOD, METHODS, Settings
from .importer import run_import
from .metrics import GroupingScore, score_grouping
from .project import Project


def _pct(x: float | None) -> str:
    return "  n/a" if x is None else f"{100 * x:5.1f}%"


def prepare(workdir: Path) -> tuple[Project, dict[str, str], synthetic.Shoot]:
    shoot = synthetic.make_shoot(workdir / "photos")
    project = Project.create(workdir / "project", shoot.root)
    run_import(project)
    files = dict(project.conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))
    truth = {files[rel]: label for rel, label in shoot.truth.items() if rel in files}
    return project, truth, shoot


def predict(project: Project, method: str, settings: Settings) -> dict[str, int]:
    version = looks.VERSION if method == LOOK_METHOD else None
    members = grouping.group_frames(grouping.load_frames(project.conn, version), method, settings)
    return {m.photo_id: m.group_no for m in members}


def describe(truth: dict[str, str], predicted: dict[str, int]) -> list[str]:
    """plain lines naming each mixed group and each split burst."""
    groups: dict[int, list[str]] = defaultdict(list)
    pieces: dict[str, set[int]] = defaultdict(set)
    for pid, g in predicted.items():
        if pid in truth:
            groups[g].append(truth[pid])
            pieces[truth[pid]].add(g)
    lines = []
    for labels in groups.values():
        names = sorted(set(labels))
        if len(names) > 1:
            lines.append("merged: " + " + ".join(names))
    for label, gs in sorted(pieces.items()):
        if len(gs) > 1:
            lines.append(f"split:  {label} into {len(gs)} groups")
    return lines


def row(method: str, settings: Settings, s: GroupingScore) -> str:
    look = {"time": "          -", "time+phash": f"{settings.max_bits:6d} bits", LOOK_METHOD: f"{settings.min_look:6.2f} cos"}
    return (
        f"{method:11s} {settings.gap_s:4g} s {look[method]}  "
        f"precision {_pct(s.precision)}  recall {_pct(s.recall)}  "
        f"wrong-merge pairs {s.false_merges:4d}  split pairs {s.false_splits:4d}  "
        f"mixed groups {s.mixed_groups:2d}  split bursts {s.fragmented_bursts:2d}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sweep", action="store_true", help="try gaps 1, 2, 3 s and 6, 10, 14 bits")
    ap.add_argument("--keep", type=Path, help="write the generated shoot and project here and keep them")
    args = ap.parse_args(argv)

    workdir = args.keep or Path(tempfile.mkdtemp(prefix="second-shooter-eval-"))
    project, truth, shoot = prepare(workdir)
    try:
        print(f"generated shoot: {len(truth)} photos in {len(set(truth.values()))} labeled bursts")
        for label, text in shoot.bursts.items():
            print(f"  {label}: {text}")
        print()
        if args.sweep:
            grid = [Settings(gap, 6.0, b) for gap in (1.0, 2.0, 3.0) for b in (6, 10, 14)]
        else:
            grid = [Settings()]
        methods = METHODS if looks.model_ready() else tuple(m for m in METHODS if m != LOOK_METHOD)
        if LOOK_METHOD not in methods:
            print(f"(the look model is not installed, so time+dinov2 is left out: {looks.GET_MODEL})")
            print()
        for settings in grid:
            for method in methods:
                if method != "time+phash" and settings.max_bits != grid[0].max_bits:
                    continue
                pred = predict(project, method, settings)
                print(row(method, settings, score_grouping(truth, pred)))
                if not args.sweep:
                    for line in describe(truth, pred):
                        print("    " + line)
        print()
        print("pairs: two photos of one burst. precision = share of photos put together that belong together;")
        print("recall = share of true same-burst pairs that were put together.")
    finally:
        project.close()
        if args.keep is None:
            shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
