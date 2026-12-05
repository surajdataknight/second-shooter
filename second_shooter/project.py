"""project folder: database, cache and export locations for one shoot."""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

SCHEMA_VERSION = 4
DB_NAME = "project.sqlite"
LOCK_NAME = "project.lock"

SCHEMA = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE import_runs (
    run_id          INTEGER PRIMARY KEY,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL
                    CHECK (status IN ('running', 'done', 'cancelled', 'interrupted')),
    files_seen      INTEGER NOT NULL DEFAULT 0,
    files_new       INTEGER NOT NULL DEFAULT 0,
    files_changed   INTEGER NOT NULL DEFAULT 0,
    files_unchanged INTEGER NOT NULL DEFAULT 0,
    files_failed    INTEGER NOT NULL DEFAULT 0,
    files_missing   INTEGER NOT NULL DEFAULT 0
);

-- one lane per camera body; clock_offset_s is added to its capture times.
-- joined_to: set by hand when this is the same body as that camera; it then shares that camera's lane and clock
CREATE TABLE cameras (
    camera_id      INTEGER PRIMARY KEY,
    key            TEXT NOT NULL UNIQUE,
    make           TEXT,
    model          TEXT,
    serial         TEXT,
    label          TEXT NOT NULL,
    clock_offset_s REAL NOT NULL DEFAULT 0,
    joined_to      INTEGER REFERENCES cameras (camera_id)
);

-- one row per distinct file content
CREATE TABLE photos (
    photo_id     TEXT PRIMARY KEY,
    sha256       TEXT NOT NULL UNIQUE,
    byte_size    INTEGER NOT NULL,
    camera_id    INTEGER NOT NULL REFERENCES cameras (camera_id),
    dt_original  TEXT,
    subsec       TEXT,
    time_offset  TEXT,
    capture_s    REAL,
    seq_no       INTEGER,
    orientation  INTEGER NOT NULL DEFAULT 1,
    width        INTEGER NOT NULL,
    height       INTEGER NOT NULL,
    phash        TEXT NOT NULL,
    hash_version TEXT NOT NULL,
    first_run    INTEGER NOT NULL REFERENCES import_runs (run_id)
);

-- one row per shoot-relative path
CREATE TABLE files (
    rel_path  TEXT PRIMARY KEY,
    photo_id  TEXT REFERENCES photos (photo_id),
    byte_size INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    status    TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'missing')),
    error     TEXT,
    last_run  INTEGER NOT NULL REFERENCES import_runs (run_id)
);
CREATE INDEX files_photo ON files (photo_id);

-- hash_version: the version of the look signal the run compared (the hash, or the model for time+dinov2)
CREATE TABLE grouping_runs (
    grouping_id   INTEGER PRIMARY KEY,
    created_at    TEXT NOT NULL,
    method        TEXT NOT NULL CHECK (method IN ('time', 'time+phash', 'time+dinov2')),
    settings      TEXT NOT NULL,
    hash_version  TEXT,
    clock_offsets TEXT NOT NULL,
    lanes         TEXT,
    app_version   TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 0
);

-- automatic membership, with the reason each frame joined or started a group.
-- look_prev, look_first: cosine similarity of the model's vectors, in time+dinov2 runs
CREATE TABLE auto_members (
    grouping_id INTEGER NOT NULL REFERENCES grouping_runs (grouping_id) ON DELETE CASCADE,
    photo_id    TEXT NOT NULL REFERENCES photos (photo_id),
    group_no    INTEGER NOT NULL,
    pos         INTEGER NOT NULL,
    gap_s       REAL,
    bits_prev   INTEGER,
    bits_first  INTEGER,
    reason      TEXT NOT NULL,
    look_prev   REAL,
    look_first  REAL,
    PRIMARY KEY (grouping_id, photo_id)
);

-- the look model's vector of each photo (384 float32, unit length), by model and source version (see looks.py)
CREATE TABLE look_vectors (
    photo_id TEXT NOT NULL REFERENCES photos (photo_id),
    version  TEXT NOT NULL,
    vector   BLOB NOT NULL,
    PRIMARY KEY (photo_id, version)
);

-- photos the user placed by hand; these win over automatic groups
CREATE TABLE manual_groups (
    photo_id TEXT PRIMARY KEY REFERENCES photos (photo_id),
    mgroup   INTEGER NOT NULL
);

-- the one undo history: split, merge, keep and unkeep, each with the state it changed before and after.
-- an undo is a row of its own, named by the undone row's undone_by; a redo is a new row of the undone kind, named by
-- the undo row's undone_by (see review.py)
CREATE TABLE group_edits (
    edit_id   INTEGER PRIMARY KEY,
    at        TEXT NOT NULL,
    kind      TEXT NOT NULL CHECK (kind IN ('split', 'merge', 'keep', 'unkeep', 'undo')),
    before    TEXT NOT NULL,
    after     TEXT NOT NULL,
    undone_by INTEGER REFERENCES group_edits (edit_id)
);

-- pictures the user keeps, by content: a renamed or missing file keeps its mark
CREATE TABLE keeps (
    photo_id TEXT PRIMARY KEY REFERENCES photos (photo_id),
    at       TEXT NOT NULL
);

-- one row per csv of the keepers written to exports/
CREATE TABLE exports (
    export_id INTEGER PRIMARY KEY,
    at        TEXT NOT NULL,
    file      TEXT NOT NULL,
    rows      INTEGER NOT NULL,
    missing   INTEGER NOT NULL,
    sha256    TEXT NOT NULL
);
"""


# steps that bring an older project's tables up to date, keyed by the version they start from
UPGRADES = {
    1: [
        # cameras joined by hand replace the folder-to-camera table, which nothing filled
        "ALTER TABLE cameras ADD COLUMN joined_to INTEGER REFERENCES cameras (camera_id)",
        "ALTER TABLE grouping_runs ADD COLUMN lanes TEXT",
        "DROP TABLE camera_folders",
    ],
    2: [
        # keep marks and their undo join the edit history: its kinds widen, which sqlite does by copying the table
        "CREATE TABLE group_edits_v3 (edit_id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL "
        "CHECK (kind IN ('split', 'merge', 'keep', 'unkeep', 'undo')), before TEXT NOT NULL, after TEXT NOT NULL, "
        "undone_by INTEGER REFERENCES group_edits_v3 (edit_id))",
        "INSERT INTO group_edits_v3 SELECT edit_id, at, kind, before, after, undone_by FROM group_edits",
        "DROP TABLE group_edits",
        "ALTER TABLE group_edits_v3 RENAME TO group_edits",
        "CREATE TABLE keeps (photo_id TEXT PRIMARY KEY REFERENCES photos (photo_id), at TEXT NOT NULL)",
        "CREATE TABLE exports (export_id INTEGER PRIMARY KEY, at TEXT NOT NULL, file TEXT NOT NULL, "
        "rows INTEGER NOT NULL, missing INTEGER NOT NULL, sha256 TEXT NOT NULL)",
    ],
    3: [
        # the look model: a third grouping method, its similarities per member and its vectors. the method check
        # widens by copying the table; columns are named, as a v1 project has lanes last
        "CREATE TABLE grouping_runs_v4 (grouping_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, method TEXT NOT NULL "
        "CHECK (method IN ('time', 'time+phash', 'time+dinov2')), settings TEXT NOT NULL, hash_version TEXT, "
        "clock_offsets TEXT NOT NULL, lanes TEXT, app_version TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0)",
        "INSERT INTO grouping_runs_v4 (grouping_id, created_at, method, settings, hash_version, clock_offsets, lanes, "
        "app_version, active) SELECT grouping_id, created_at, method, settings, hash_version, clock_offsets, lanes, "
        "app_version, active FROM grouping_runs",
        "DROP TABLE grouping_runs",
        "ALTER TABLE grouping_runs_v4 RENAME TO grouping_runs",
        "ALTER TABLE auto_members ADD COLUMN look_prev REAL",
        "ALTER TABLE auto_members ADD COLUMN look_first REAL",
        "CREATE TABLE look_vectors (photo_id TEXT NOT NULL REFERENCES photos (photo_id), version TEXT NOT NULL, "
        "vector BLOB NOT NULL, PRIMARY KEY (photo_id, version))",
    ],
}


class ProjectError(Exception):
    """a project folder that cannot be used."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def is_inside(child: Path, parent: Path) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def repo_root(path: Path) -> Path | None:
    """the nearest folder at or above path that holds a .git entry."""
    p = Path(path).resolve()
    for folder in (p, *p.parents):
        if (folder / ".git").exists():
            return folder
    return None


def check_folders(source: Path, project: Path) -> None:
    source, project = Path(source), Path(project)
    if not source.is_dir():
        raise ProjectError(f"photo folder not found: {source}")
    if is_inside(project, source):
        raise ProjectError("the project folder must not be inside the photo folder")
    if is_inside(source, project):
        raise ProjectError("the photo folder must not be inside the project folder")
    repo = repo_root(project)
    if repo is not None:
        raise ProjectError(f"the project folder must not be inside a code repository ({repo})")


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _upgrade(conn: sqlite3.Connection, version: int) -> None:
    """all steps in one transaction, so an interrupted upgrade leaves the project as it was.

    foreign keys are off meanwhile: dropping a copied table would otherwise delete the rows that point at it
    (auto_members at grouping_runs); they are checked before the commit.
    """
    if version == SCHEMA_VERSION:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            while version != SCHEMA_VERSION:
                for statement in UPGRADES[version]:
                    conn.execute(statement)
                version += 1
            conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),))
            broken = conn.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise sqlite3.IntegrityError(f"{len(broken)} rows point at rows that are gone, e.g. {tuple(broken[0])}")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


class FolderLock:
    """held while a project is open, so a second window cannot open it too.

    the system lets go of it when the holder closes the file or ends, even after a crash.
    """

    def __init__(self, path: Path):
        self.fd: int | None = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise ProjectError("this project is already open in another window") from None

    def release(self) -> None:
        if self.fd is None:
            return
        if sys.platform == "win32":
            import msvcrt

            os.lseek(self.fd, 0, os.SEEK_SET)
            msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        os.close(self.fd)
        self.fd = None


class Project:
    def __init__(self, folder: Path):
        self.folder = Path(folder).resolve()
        self.db_path = self.folder / DB_NAME
        self.thumbs = self.folder / "cache" / "thumbs"
        self.exports = self.folder / "exports"
        self.lock = FolderLock(self.folder / LOCK_NAME)
        self.conn: sqlite3.Connection | None = None
        try:
            self.conn = connect(self.db_path)
            self.source = Path(self.meta("source_root"))
        except BaseException:
            self.close()
            raise

    @classmethod
    def create(cls, folder: Path, source: Path) -> "Project":
        folder, source = Path(folder), Path(source)
        check_folders(source, folder)
        if (folder / DB_NAME).exists():
            raise ProjectError(f"a project already exists in {folder}")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cache" / "thumbs").mkdir(parents=True, exist_ok=True)
        (folder / "exports").mkdir(exist_ok=True)
        conn = connect(folder / DB_NAME)
        with conn:
            conn.executescript(SCHEMA)
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("source_root", str(source.resolve())),
                    ("created_at", now_iso()),
                    ("app_version", __version__),
                ],
            )
        conn.close()
        return cls(folder)

    @classmethod
    def open(cls, folder: Path) -> "Project":
        folder = Path(folder)
        if not (folder / DB_NAME).exists():
            raise ProjectError(f"no project in {folder}")
        project = cls(folder)
        version = int(project.meta("schema_version"))
        if version not in UPGRADES and version != SCHEMA_VERSION:
            project.close()
            raise ProjectError(f"project schema {version} is not supported (expected {SCHEMA_VERSION})")
        repo = repo_root(project.folder)
        if repo is not None:
            project.close()
            raise ProjectError(f"the project folder must not be inside a code repository ({repo})")
        try:
            _upgrade(project.conn, version)
        except sqlite3.Error as e:
            project.close()
            raise ProjectError(f"could not bring this project's tables up to date: {e}") from e
        except BaseException:
            project.close()
            raise
        with project.conn:
            project.conn.execute(
                "UPDATE import_runs SET status = 'interrupted' WHERE status = 'running'"
            )
        return project

    def meta(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise ProjectError(f"project is missing '{key}'")
        return row["value"]

    def set_source(self, source: Path) -> None:
        """point the project at the photo folder after it moved; paths stay shoot-relative."""
        check_folders(source, self.folder)
        with self.conn:
            self.conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'source_root'", (str(Path(source).resolve()),)
            )
        self.source = Path(source).resolve()

    def connect(self) -> sqlite3.Connection:
        """a separate connection, for a worker thread."""
        return connect(self.db_path)

    def thumb_path(self, sha256: str) -> Path:
        return self.thumbs / f"{sha256}.jpg"

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
        self.lock.release()
