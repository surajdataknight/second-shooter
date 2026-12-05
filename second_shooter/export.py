"""the keepers csv: one row per kept picture, with its stable id and shoot-relative path.

every kept picture gets a row, so the file matches the picks exactly. each file is looked for on disk at export;
a kept picture with no file found is still listed, at the path it was last seen at, with status missing. rows go
a-z by path, case ignored, so the same picks give the same file. utf-8 with a byte-order mark, which a spreadsheet
opened by double-click needs to read non-english folder names; windows line ends. each export is a new file in the
project's exports folder, never one written over, and a row in the exports table.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .project import Project, now_iso

FIELDS = ("photo_id", "path", "status")
PART = "keepers.csv.part"


class NothingKept(Exception):
    pass


@dataclass
class Exported:
    file: Path
    rows: int
    missing: list[str]


def keeper_rows(conn: sqlite3.Connection, source: Path) -> list[dict[str, str]]:
    rows = []
    for (pid,) in conn.execute("SELECT photo_id FROM keeps"):
        files = conn.execute(
            "SELECT rel_path, status FROM files WHERE photo_id = ? ORDER BY last_run DESC, rel_path", (pid,)
        ).fetchall()
        ok = sorted(f["rel_path"] for f in files if f["status"] == "ok")
        here = next((p for p in ok if (source / p).is_file()), None)
        if here is not None:
            rows.append({"photo_id": pid, "path": here, "status": "ok"})
        else:
            last = ok[0] if ok else files[0]["rel_path"] if files else ""
            rows.append({"photo_id": pid, "path": last, "status": "missing"})
    rows.sort(key=lambda r: (r["path"].casefold(), r["path"], r["photo_id"]))
    return rows


def to_csv(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator="\r\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def export_keepers(project: Project, now: datetime | None = None) -> Exported:
    conn = project.conn
    rows = keeper_rows(conn, project.source)
    if not rows:
        raise NothingKept()
    data = to_csv(rows)
    folder = project.exports
    folder.mkdir(parents=True, exist_ok=True)
    # written whole under a work name first, so a crash never leaves a cut-off csv under a real name
    part = folder / PART
    with open(part, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    stamp = (now or datetime.now()).strftime("%Y-%m-%d-%H%M%S")
    n = 1
    while True:
        target = folder / (f"keepers-{stamp}.csv" if n == 1 else f"keepers-{stamp}-{n}.csv")
        if not target.exists():
            try:
                os.rename(part, target)  # on windows this refuses to replace a file that appeared meanwhile
                break
            except FileExistsError:
                pass
        n += 1
    missing = [r["path"] for r in rows if r["status"] == "missing"]
    with conn:
        conn.execute(
            "INSERT INTO exports (at, file, rows, missing, sha256) VALUES (?, ?, ?, ?, ?)",
            (now_iso(), target.name, len(rows), len(missing), hashlib.sha256(data).hexdigest()),
        )
    return Exported(target, len(rows), missing)
