"""import a photo folder: fingerprints, capture metadata, thumbnails and perceptual hashes, then
the look model's vectors (when it is installed) from the thumbnails.

originals are only opened for reading. a run can be stopped at any point and started again:
finished files are committed in small batches and skipped next time when size and mtime match;
a photo's vector is made once per model version.
"""

from __future__ import annotations

import hashlib
import io
import os
import queue
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import imagehash
from PIL import Image, ImageOps

from . import looks
from .exifdata import Capture, read_capture, sequence_number
from .project import Project, now_iso

JPEG_EXT = {".jpg", ".jpeg", ".jpe"}
THUMB_PX = 320
HASH_VERSION = f"phash64/imagehash-{imagehash.__version__}/thumb{THUMB_PX}"
COMMIT_EVERY_S = 0.5
COMMIT_EVERY_N = 50
# the first files of a run are committed one at a time, so the first screen of tiles
# (10 x 5 in a window that fills a 1920 x 1080 screen) fills as the files are read
COMMIT_FIRST_ONE_BY_ONE = 50
# folder a camera makes inside DCIM: 100-999 plus five characters, e.g. 100CANON
DCF_FOLDER = re.compile(r"^[1-9][0-9]{2}[A-Z0-9_]{5}$", re.IGNORECASE)
# thumbnails per pass of the look model, and so per commit
LOOK_BATCH = 8

EventSink = Callable[[str, dict], None]


@dataclass
class Entry:
    rel_path: str
    abs_path: Path
    size: int
    mtime_ns: int


@dataclass
class Decoded:
    capture: Capture
    width: int
    height: int
    phash: str


@dataclass
class Result:
    entry: Entry
    sha256: str | None = None
    decoded: Decoded | None = None
    error: str | None = None


@dataclass
class ImportSummary:
    run_id: int
    status: str = "running"
    seen: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    failed: int = 0
    missing: int = 0
    looked: int = 0  # photos given a look-model vector
    failures: list[tuple[str, str]] = field(default_factory=list)


def scan(source: Path) -> list[Entry]:
    """every jpeg under source, sorted by shoot-relative path."""
    source = Path(source)
    entries = []
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames.sort(key=str.lower)
        for name in filenames:
            if Path(name).suffix.lower() not in JPEG_EXT:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(source).as_posix()
            try:
                st = path.stat()
                entries.append(Entry(rel, path, st.st_size, st.st_mtime_ns))
            except OSError:
                entries.append(Entry(rel, path, -1, -1))
    entries.sort(key=lambda e: (e.rel_path.lower(), e.rel_path))
    return entries


def decode(data: bytes) -> tuple[Decoded, Image.Image]:
    """read metadata, make an upright thumbnail and hash it."""
    im = Image.open(io.BytesIO(data))
    # many cameras add a preview after the picture, which pillow reads as mpo; frame 0 is the picture itself
    if im.format not in ("JPEG", "MPO"):
        raise ValueError(f"not a jpeg ({im.format})")
    width, height = im.size
    cap = read_capture(im.getexif())
    if cap.orientation in (5, 6, 7, 8):
        width, height = height, width
    im.draft("RGB", (THUMB_PX, THUMB_PX))
    im.load()
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((THUMB_PX, THUMB_PX), Image.Resampling.LANCZOS)
    return Decoded(cap, width, height, str(imagehash.phash(im))), im


def warm_up() -> None:
    """load what an import needs ahead of the first photo: imagehash loads scipy on its first call; then the look
    model, which the import uses once its files are read."""
    imagehash.phash(Image.new("L", (64, 64)))
    looks.embedder()


def save_thumb(im: Image.Image, thumb_path: Path) -> None:
    # the cache folder may have been deleted since the project was made
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = thumb_path.with_name(f"{thumb_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    im.save(tmp, "JPEG", quality=85)
    try:
        os.replace(tmp, thumb_path)
    except OSError:
        tmp.unlink(missing_ok=True)
        if not thumb_path.exists():
            raise


def read_entry(entry: Entry, skip_decode: Callable[[str], bool], thumb_for: Callable[[str], Path]) -> Result:
    if entry.size < 0:
        return Result(entry, error="cannot read file information")
    try:
        with open(entry.abs_path, "rb") as f:
            data = f.read()
    except OSError as e:
        return Result(entry, error=f"cannot read: {e}")
    sha = hashlib.sha256(data).hexdigest()
    if skip_decode(sha):
        return Result(entry, sha)
    try:
        decoded, thumb = decode(data)
    except Exception as e:  # any decoder failure marks the file as failed
        return Result(entry, sha, error=f"cannot decode: {e}")
    try:
        save_thumb(thumb, thumb_for(sha))
    except Exception as e:
        return Result(entry, sha, error=f"cannot save thumbnail: {e}")
    return Result(entry, sha, decoded)


def camera_folder(rel_path: str, source_name: str) -> str:
    """the photo's folder without the ones the camera made: DCIM and the numbered folders right inside it."""
    parts = rel_path.split("/")[:-1]
    keep = []
    for i, name in enumerate(parts):
        parent = parts[i - 1] if i else source_name
        if name.lower() == "dcim" or (parent.lower() == "dcim" and DCF_FOLDER.match(name)):
            continue
        keep.append(name)
    return "/".join(keep)


class _Cameras:
    def __init__(self, conn: sqlite3.Connection, source_name: str):
        self.conn = conn
        self.source_name = source_name
        self.by_key = {r["key"]: r["camera_id"] for r in conn.execute("SELECT key, camera_id FROM cameras")}

    def for_photo(self, cap: Capture, rel_path: str) -> int:
        """the camera row for this photo; a camera joined to another by hand keeps its row, so new photos follow."""
        if cap.make or cap.model:
            key = f"{cap.make or ''}|{cap.model or ''}|{cap.serial or ''}"
            label = cap.model or cap.make
            if cap.serial:
                label += f" #{cap.serial[-4:]}"
        else:
            key, label = "unknown", "unknown camera"
        folder = camera_folder(rel_path, self.source_name)
        if not cap.serial and folder:
            # without a serial two bodies of one model look alike, so each folder is its own camera
            key += f"|{folder}"
            label += f" ({folder})"
        if key not in self.by_key:
            cur = self.conn.execute(
                "INSERT INTO cameras (key, make, model, serial, label) VALUES (?, ?, ?, ?, ?)",
                (key, cap.make, cap.model, cap.serial, label),
            )
            self.by_key[key] = cur.lastrowid
        return self.by_key[key]


def _photo_id(sha: str, taken: set[str]) -> str:
    for n in range(12, 65, 4):
        candidate = sha[:n]
        if candidate not in taken:
            return candidate
    raise RuntimeError("photo id space exhausted")


def run_import(
    project: Project,
    cancel: threading.Event | None = None,
    on_event: EventSink | None = None,
    workers: int | None = None,
) -> ImportSummary:
    emit = on_event or (lambda kind, data: None)
    workers = workers or max(1, min(4, os.cpu_count() or 1))
    conn = project.connect()
    try:
        with conn:
            run_id = conn.execute(
                "INSERT INTO import_runs (started_at, status) VALUES (?, 'running')", (now_iso(),)
            ).lastrowid
        summary = ImportSummary(run_id)
        try:
            _import(project, conn, summary, cancel, emit, workers)
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            with conn:
                conn.execute(
                    "UPDATE import_runs SET status = 'interrupted', finished_at = ? WHERE run_id = ?",
                    (now_iso(), run_id),
                )
            raise
        emit("done", {"summary": summary})
        return summary
    finally:
        conn.close()


def _import(project, conn, summary, cancel, emit, workers) -> None:
    run_id = summary.run_id
    entries = scan(project.source)
    summary.seen = len(entries)
    emit("start", {"total": len(entries)})

    existing = {
        r["rel_path"]: r
        for r in conn.execute(
            "SELECT f.rel_path, f.byte_size, f.mtime_ns, f.status, p.sha256 "
            "FROM files f LEFT JOIN photos p USING (photo_id)"
        )
    }
    by_sha = {r["sha256"]: r["photo_id"] for r in conn.execute("SELECT sha256, photo_id FROM photos")}
    taken_ids = set(by_sha.values())
    cameras = _Cameras(conn, Path(project.source).name)

    todo, unchanged = [], []
    for e in entries:
        old = existing.get(e.rel_path)
        if (
            old is not None
            and old["status"] == "ok"
            and old["byte_size"] == e.size
            and old["mtime_ns"] == e.mtime_ns
            and project.thumb_path(old["sha256"]).exists()
        ):
            unchanged.append(e.rel_path)
        else:
            todo.append(e)
    with conn:
        conn.executemany(
            "UPDATE files SET last_run = ? WHERE rel_path = ?", [(run_id, rel) for rel in unchanged]
        )
    summary.unchanged = len(unchanged)
    done = len(unchanged)
    emit("progress", {"done": done, "total": len(entries)})

    def skip_decode(sha: str) -> bool:
        return sha in by_sha and project.thumb_path(sha).exists()

    def write(res: Result) -> tuple[str, dict]:
        e = res.entry
        old = existing.get(e.rel_path)
        if res.error:
            conn.execute(
                "INSERT OR REPLACE INTO files (rel_path, photo_id, byte_size, mtime_ns, status, error, last_run) "
                "VALUES (?, NULL, ?, ?, 'failed', ?, ?)",
                (e.rel_path, max(e.size, 0), max(e.mtime_ns, 0), res.error, run_id),
            )
            summary.failed += 1
            summary.failures.append((e.rel_path, res.error))
            return "failed", {"rel_path": e.rel_path, "error": res.error}
        photo_id = by_sha.get(res.sha256)
        new_photo = photo_id is None
        if new_photo:
            d = res.decoded
            cap = d.capture
            photo_id = _photo_id(res.sha256, taken_ids)
            conn.execute(
                "INSERT INTO photos (photo_id, sha256, byte_size, camera_id, dt_original, subsec, time_offset, "
                "capture_s, seq_no, orientation, width, height, phash, hash_version, first_run) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    photo_id, res.sha256, e.size, cameras.for_photo(cap, e.rel_path),
                    cap.dt_original, cap.subsec, cap.time_offset, cap.capture_s,
                    sequence_number(Path(e.rel_path).stem), cap.orientation,
                    d.width, d.height, d.phash, HASH_VERSION, run_id,
                ),
            )
            by_sha[res.sha256] = photo_id
            taken_ids.add(photo_id)
        conn.execute(
            "INSERT OR REPLACE INTO files (rel_path, photo_id, byte_size, mtime_ns, status, error, last_run) "
            "VALUES (?, ?, ?, ?, 'ok', NULL, ?)",
            (e.rel_path, photo_id, e.size, e.mtime_ns, run_id),
        )
        if old is None:
            summary.new += 1
        elif old["byte_size"] != e.size or old["mtime_ns"] != e.mtime_ns:
            summary.changed += 1
        else:
            summary.unchanged += 1
        return "photo", {
            "rel_path": e.rel_path,
            "photo_id": photo_id,
            "sha256": res.sha256,
            "thumb": str(project.thumb_path(res.sha256)),
            "new_photo": new_photo,
        }

    cancelled = False
    pending: deque = deque()
    queued: list[tuple[str, dict]] = []
    written = 0
    last_commit = time.monotonic()
    it = iter(todo)
    with ThreadPoolExecutor(max_workers=workers) as pool:

        def submit_next() -> None:
            e = next(it, None)
            if e is not None:
                pending.append(pool.submit(read_entry, e, skip_decode, project.thumb_path))

        for _ in range(workers * 2):
            submit_next()
        conn.execute("BEGIN")
        while pending:
            if cancel is not None and cancel.is_set():
                cancelled = True
                for f in pending:
                    f.cancel()
                break
            res = pending.popleft().result()
            submit_next()
            queued.append(write(res))
            done += 1
            written += 1
            if (
                written <= COMMIT_FIRST_ONE_BY_ONE
                or len(queued) >= COMMIT_EVERY_N
                or time.monotonic() - last_commit >= COMMIT_EVERY_S
            ):
                conn.execute("COMMIT")
                for kind, data in queued:
                    emit(kind, data)
                emit("progress", {"done": done, "total": len(entries)})
                queued.clear()
                last_commit = time.monotonic()
                conn.execute("BEGIN")
        conn.execute("COMMIT")
        for kind, data in queued:
            emit(kind, data)
        emit("progress", {"done": done, "total": len(entries)})

    if not cancelled:
        with conn:
            summary.missing = conn.execute(
                "UPDATE files SET status = 'missing' WHERE last_run != ? AND status != 'missing'", (run_id,)
            ).rowcount
        cancelled = not _add_looks(project, conn, summary, cancel, emit)
    with conn:
        summary.status = "cancelled" if cancelled else "done"
        conn.execute(
            "UPDATE import_runs SET status = ?, finished_at = ?, files_seen = ?, files_new = ?, "
            "files_changed = ?, files_unchanged = ?, files_failed = ?, files_missing = ? WHERE run_id = ?",
            (
                summary.status, now_iso(), summary.seen, summary.new, summary.changed,
                summary.unchanged, summary.failed, summary.missing, run_id,
            ),
        )


def _add_looks(project, conn, summary, cancel, emit) -> bool:
    """the look model's vector for each present photo that has none, from its thumbnail; nothing when the model is
    not installed. false when stopped. a thumbnail that cannot be read leaves its photo without a vector, so it
    joins its neighbours on time alone."""
    if not looks.model_ready():
        return True
    todo = conn.execute(
        "SELECT p.photo_id, p.sha256 FROM photos p WHERE EXISTS (SELECT 1 FROM files f WHERE f.photo_id = p.photo_id "
        "AND f.status = 'ok') AND NOT EXISTS (SELECT 1 FROM look_vectors v WHERE v.photo_id = p.photo_id AND "
        "v.version = ?) ORDER BY p.photo_id",
        (looks.VERSION,),
    ).fetchall()
    if not todo:
        return True
    # shown before the model loads: right after the window starts, loading can take a few seconds
    emit("progress", {"done": 0, "total": len(todo), "stage": "looks"})
    model = looks.embedder()
    for i in range(0, len(todo), LOOK_BATCH):
        if cancel is not None and cancel.is_set():
            return False
        ids, images = [], []
        for photo_id, sha in todo[i : i + LOOK_BATCH]:
            try:
                with Image.open(project.thumb_path(sha)) as im:
                    images.append(im.convert("RGB"))
                ids.append(photo_id)
            except OSError:
                continue
        if images:
            vectors = model.vectors(images)
            with conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO look_vectors (photo_id, version, vector) VALUES (?, ?, ?)",
                    [(pid, looks.VERSION, looks.to_blob(v)) for pid, v in zip(ids, vectors)],
                )
            summary.looked += len(ids)
        emit("progress", {"done": min(i + LOOK_BATCH, len(todo)), "total": len(todo), "stage": "looks"})
    return True


class ImportJob:
    """runs an import on a background thread; events arrive on a queue as (kind, data), or go to on_event."""

    def __init__(self, project: Project, workers: int | None = None, on_event: EventSink | None = None):
        self.project = project
        self.workers = workers
        self.events: queue.Queue = queue.Queue()
        self.on_event: EventSink = on_event or (lambda kind, data: self.events.put((kind, data)))
        self.cancel = threading.Event()
        self.summary: ImportSummary | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, name="import", daemon=True)

    def start(self) -> "ImportJob":
        self.thread.start()
        return self

    def _run(self) -> None:
        try:
            self.summary = run_import(self.project, self.cancel, self.on_event, self.workers)
        except BaseException as e:
            self.error = e
            self.on_event("error", {"error": str(e)})

    def stop(self) -> None:
        self.cancel.set()

    def join(self, timeout: float | None = None) -> None:
        self.thread.join(timeout)

    @property
    def running(self) -> bool:
        return self.thread.is_alive()
