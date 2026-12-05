"""the engine behind the window: a child process of the window that answers it over stdin and stdout.

one json object per line each way. a request {"id", "cmd", "args"} gets one reply with the same id:
{"id", "result"} or {"id", "error": {"kind", "message"}}. events carry no id: import progress, new
photos, the end of an import. the engine quits when its stdin closes, so the project's lock is let go
even when the window crashes.

    python -m second_shooter.engine     # started by the window, not by hand
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Callable, Iterable

from . import export, grouping, importer, looks, review
from .grouping import LOOK_METHOD, METHODS, Settings
from .importer import ImportJob
from .project import Project, ProjectError

BUSY_EDIT = "Wait for the import to finish before changing groups."
BUSY_REGROUP = "Wait for the import to finish before regrouping."
BUSY_CAMERAS = "Wait for the import to finish, then press Apply again."
BAD_SECONDS = "Enter a number of seconds, e.g. -90 or 12.5"
NOTHING_KEPT = "Nothing is kept yet. Press K on a photo to keep it, then export again."
NOTHING_TO_UNDO = "nothing to undo"
NOTHING_TO_REDO = "nothing to redo"
NO_MODEL = (
    "The look model (DINOv2) is not installed, so photos are grouped by time only. To install it once, run in "
    f"PowerShell, from the app's folder:\n{looks.GET_MODEL}"
)
LOOKING_FIRST = "Comparing looks first; the groups update when that ends."
STOP_WAIT_S = 10
FLUSH_EVERY_S = 0.1


class Refused(Exception):
    """a request the engine turns down. kind tells the window how to show it:
    project, error and bug as an error box, info as a message box, busy on the status line, bell as a beep,
    none not at all."""

    def __init__(self, kind: str, message: str, **extra):
        super().__init__(message)
        self.kind = kind
        self.extra = extra


def photo_query(conn, where: str = "", args: tuple = ()):
    return conn.execute(
        "SELECT p.photo_id, p.sha256, p.dt_original, p.subsec, COALESCE(j.label, c.label) AS label, "
        "MIN(f.rel_path) AS path, COUNT(f.rel_path) AS copies "
        "FROM photos p JOIN cameras c USING (camera_id) LEFT JOIN cameras j ON j.camera_id = c.joined_to "
        "JOIN files f ON f.photo_id = p.photo_id AND f.status = 'ok' "
        f"{where} GROUP BY p.photo_id",
        args,
    )


def photo_info(r) -> dict:
    when = "no capture time"
    if r["dt_original"]:
        when = r["dt_original"][11:19] + (f".{r['subsec']}" if r["subsec"] else "")
    return {
        "photo_id": r["photo_id"], "sha256": r["sha256"], "path": r["path"], "copies": r["copies"],
        "when": when, "camera": r["label"],
    }


class Engine:
    """one project at a time. requests and import events are handled one by one on the thread that runs the
    engine, so the project's connection is only used there."""

    def __init__(self, send: Callable[[dict], None]):
        self.send = send
        self.inbox: queue.Queue = queue.Queue()
        self.outbox: list[dict] = []
        self.flushed = time.monotonic()
        self.project: Project | None = None
        self.job: ImportJob | None = None
        self.job_no = 0
        self.importing = False
        self.method = default_method()
        self.known: set[str] = set()  # photos the window has been told about
        # loads while the user picks a folder, so the first photo of an import is not held up by it
        threading.Thread(target=importer.warm_up, name="warm-up", daemon=True).start()

    # the loop

    def run(self, lines: Iterable[bytes]) -> None:
        """answer requests until lines run out (the window closed its end), then let go of the project."""

        def read() -> None:
            try:
                for line in lines:
                    if line.strip():
                        self.inbox.put(("request", line))
            finally:
                self.inbox.put(None)

        threading.Thread(target=read, name="stdin", daemon=True).start()
        try:
            while self.step():
                pass
        finally:
            self.shutdown()

    def step(self, timeout: float | None = None) -> bool:
        """handle one request or import event; False once the window has gone."""
        item = self.inbox.get(timeout=timeout)
        if item is None:
            return False
        if item[0] == "request":
            self._request(item[1])
        else:
            _, job_no, kind, data = item
            self._import_event(job_no, kind, data)
        if self.inbox.empty() or time.monotonic() - self.flushed >= FLUSH_EVERY_S:
            self.flush()
        return True

    def flush(self) -> None:
        for msg in self.outbox:
            self.send(msg)
        self.outbox.clear()
        self.flushed = time.monotonic()

    def shutdown(self) -> None:
        self._stop_import(wait=True)
        if self.project is not None:
            self.project.close()
            self.project = None

    def _request(self, line: bytes) -> None:
        try:
            req = json.loads(line)
            rid, cmd, args = req["id"], req["cmd"], req.get("args") or {}
        except (ValueError, KeyError, TypeError):
            print(f"engine: bad request {line[:200]!r}", file=sys.stderr)
            return
        self.flush()
        self.send(self.call(cmd, args, rid))

    def call(self, cmd: str, args: dict | None = None, rid: object = None) -> dict:
        handler = getattr(self, f"cmd_{cmd}", None)
        try:
            if handler is None:
                raise Refused("bug", f"unknown request {cmd!r}")
            return {"id": rid, "result": handler(**(args or {}))}
        except Refused as e:
            return {"id": rid, "error": {"kind": e.kind, "message": str(e), **e.extra}}
        except Exception as e:  # a bug: report it and keep the engine running
            traceback.print_exc(file=sys.stderr)
            return {"id": rid, "error": {"kind": "bug", "message": f"{type(e).__name__}: {e}"}}

    # projects

    def _conn(self):
        if self.project is None:
            raise Refused("none", "no project is open")
        return self.project.conn

    def cmd_open(self, folder: str) -> dict:
        self._stop_import(wait=True)
        folder = Path(folder)
        if self.project is not None and self.project.folder == folder.resolve():
            # this engine holds the project's lock; let go of it before opening the project again
            self.project.close()
            self.project = None
        try:
            project = Project.open(folder)
        except ProjectError as e:
            raise Refused("project", str(e), has_project=self.project is not None) from None
        if self.project is not None:
            self.project.close()
        self.project = project
        conn = project.conn
        failed = conn.execute("SELECT COUNT(*) FROM files WHERE status = 'failed'").fetchone()[0]
        run = conn.execute("SELECT method FROM grouping_runs WHERE active = 1").fetchone()
        if run:
            self.method = run["method"]
        if self.method == LOOK_METHOD and not looks.model_ready():
            self.method = "time"
        sheet = self._sheet()
        missing = not project.source.is_dir()
        if not missing:
            self._start_import()
        return {
            "project": {
                "folder": str(project.folder), "thumbs": str(project.thumbs), "name": project.source.name,
                "source": str(project.source), "source_missing": missing,
            },
            "failed": failed,
            "importing": self.importing,
            "sheet": sheet,
        }

    def cmd_create(self, folder: str, source: str) -> dict:
        try:
            Project.create(Path(folder), Path(source)).close()
        except ProjectError as e:
            raise Refused("project", str(e), has_project=self.project is not None) from None
        return self.cmd_open(folder)

    def cmd_sheet(self) -> dict:
        self._conn()
        return self._sheet()

    def _settings(self) -> Settings:
        row = self._conn().execute("SELECT settings FROM grouping_runs WHERE active = 1").fetchone()
        return Settings(**json.loads(row["settings"])) if row else Settings()

    def _sheet(self) -> dict:
        conn = self._conn()
        photos = [photo_info(r) for r in photo_query(conn)]
        self.known = {p["photo_id"] for p in photos}
        gid = grouping.active_grouping(conn)
        members = {}
        if gid:
            members = {
                m.photo_id: {
                    "reason": m.reason, "gap_s": m.gap_s, "bits_prev": m.bits_prev, "bits_first": m.bits_first,
                    "look_prev": m.look_prev, "look_first": m.look_first,
                }
                for m in grouping.stored_members(conn, gid)
            }
        manual = {r[0] for r in conn.execute("SELECT photo_id FROM manual_groups")}
        close_calls = {b: why for a, b, why in grouping.uncertain_neighbours(conn, gid) if b not in manual}
        groups = [{"photo_ids": g.photo_ids, "manual": g.manual} for g in grouping.effective_groups(conn, gid)]
        return {
            "photos": photos, "members": members, "close_calls": close_calls, "groups": groups, "method": self.method,
            "keeps": sorted(review.kept(conn)), "look_model": looks.model_ready(),
        }

    # import

    def cmd_rescan(self) -> dict:
        self._conn()
        started = not self.importing
        if started:
            self._start_import()
        return {"started": started}

    def cmd_stop(self) -> dict:
        self._stop_import(wait=False)
        return {}

    def cmd_failed(self) -> list[dict]:
        rows = self._conn().execute("SELECT rel_path, error FROM files WHERE status = 'failed' ORDER BY rel_path")
        return [{"rel_path": r["rel_path"], "error": r["error"]} for r in rows]

    def _start_import(self) -> None:
        self.job_no += 1
        job_no = self.job_no
        self.importing = True
        self.job = ImportJob(
            self.project, on_event=lambda kind, data: self.inbox.put(("import", job_no, kind, data))
        ).start()

    def _stop_import(self, wait: bool) -> None:
        if self.job is not None and self.job.running:
            self.job.stop()
            if wait:
                self.job.join(STOP_WAIT_S)
        if wait:
            # events still on their way from that job are dropped
            self.job = None
            self.job_no += 1
            self.importing = False

    def _emit(self, msg: dict) -> None:
        last = self.outbox[-1] if self.outbox else None
        if last is not None and last["event"] == msg["event"] == "photos":
            last["photos"].extend(msg["photos"])
        elif last is not None and last["event"] == msg["event"] == "import" and last["kind"] == msg["kind"] == "progress":
            last.update(msg)
        elif last is not None and last["event"] == msg["event"] == "import" and last["kind"] == msg["kind"] == "failed":
            last["count"] += msg["count"]
        else:
            self.outbox.append(msg)

    def _import_event(self, job_no: int, kind: str, data: dict) -> None:
        if job_no != self.job_no or self.project is None:
            return
        try:
            self._on_import(kind, data)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._emit({"event": "engine_error", "message": f"{type(e).__name__}: {e}"})

    def _on_import(self, kind: str, data: dict) -> None:
        conn = self.project.conn
        if kind == "start":
            self._emit({"event": "import", "kind": "start", "total": data["total"]})
        elif kind == "progress":
            self._emit({
                "event": "import", "kind": "progress", "done": data["done"], "total": data["total"],
                "stage": data.get("stage", "files"),
            })
        elif kind == "photo":
            pid = data["photo_id"]
            if pid not in self.known:
                row = photo_query(conn, "WHERE p.photo_id = ?", (pid,)).fetchone()
                if row is not None:
                    self.known.add(pid)
                    self._emit({"event": "photos", "photos": [photo_info(row)]})
        elif kind == "failed":
            self._emit({"event": "import", "kind": "failed", "count": 1})
        elif kind == "done":
            self.importing = False
            summary = data["summary"]
            looked = summary.looked and self.method == LOOK_METHOD
            if summary.new or summary.changed or summary.missing or looked or grouping.active_grouping(conn) is None:
                grouping.run_grouping(conn, self.method, self._settings())
            self._emit({"event": "import_done", "failed": summary.failed, "sheet": self._sheet()})
        elif kind == "error":
            self.importing = False
            self._emit({"event": "import_error", "error": data["error"], "sheet": self._sheet()})

    # groups

    def _editable(self, busy: str) -> None:
        self._conn()
        if self.importing:
            raise Refused("busy", busy)

    def cmd_split(self, photo_id: str) -> dict:
        self._editable(BUSY_EDIT)
        try:
            grouping.split(self.project.conn, photo_id)
        except (ValueError, KeyError) as e:
            raise Refused("bell", str(e)) from None
        return self._sheet()

    def cmd_merge(self, photo_ids: list[str]) -> dict:
        self._editable(BUSY_EDIT)
        try:
            grouping.merge(self.project.conn, photo_ids)
        except (ValueError, KeyError) as e:
            raise Refused("bell", str(e)) from None
        return self._sheet()

    def cmd_regroup(self, method: str | None = None) -> dict | None:
        if method is not None:
            if method not in METHODS:
                raise Refused("bug", f"unknown method {method!r}")
            if method == LOOK_METHOD and not looks.model_ready():
                # the window puts its menu back to the method in use
                raise Refused("info", NO_MODEL, method=self.method)
            # chosen even when the regroup must wait: the end of the import groups with it
            self.method = method
        if self.project is None:
            return None
        self._editable(BUSY_REGROUP)
        if self.method == LOOK_METHOD and grouping.missing_looks(self.project.conn):
            # photos imported before the model was installed: the import makes their vectors, then groups
            self._start_import()
            raise Refused("busy", LOOKING_FIRST)
        grouping.run_grouping(self.project.conn, self.method, self._settings())
        return self._sheet()

    # keep marks and the undo history

    def cmd_keep(self, photo_id: str, kept: bool) -> dict:
        """allowed during an import: a keep mark does not depend on the groups."""
        try:
            review.set_kept(self._conn(), photo_id, kept)
        except KeyError as e:
            raise Refused("bell", str(e)) from None
        return {"kept": {photo_id: kept}}

    def _history(self, step: str) -> dict:
        conn = self._conn()
        found = review.next_undo(conn) if step == "undo" else review.next_redo(conn)
        if found is None:
            raise Refused("bell", NOTHING_TO_UNDO if step == "undo" else NOTHING_TO_REDO)
        kind = (found if step == "undo" else found[1])["kind"]
        if kind in review.GROUP_KINDS and self.importing:
            raise Refused("busy", BUSY_EDIT)
        change = review.undo(conn) if step == "undo" else review.redo(conn)
        return {
            "what": change.kind, "photo_ids": change.photo_ids, "kept": change.kept,
            "sheet": self._sheet() if change.groups else None,
        }

    def cmd_undo(self) -> dict:
        return self._history("undo")

    def cmd_redo(self) -> dict:
        return self._history("redo")

    def cmd_export(self) -> dict:
        self._conn()
        try:
            done = export.export_keepers(self.project)
        except export.NothingKept:
            raise Refused("info", NOTHING_KEPT) from None
        except OSError as e:
            raise Refused("error", f"The keepers file could not be written: {e}") from None
        return {"file": str(done.file), "rows": done.rows, "missing": done.missing}

    def cmd_original(self, photo_id: str) -> dict:
        """the file the window shows a photo from in the compare view: one of its files found on disk. asked by the
        window's main process only, never by the page."""
        conn = self._conn()
        for (rel,) in conn.execute(
            "SELECT rel_path FROM files WHERE photo_id = ? AND status = 'ok' ORDER BY rel_path", (photo_id,)
        ):
            file = self.project.source / rel
            if file.is_file():
                return {"file": str(file)}
        raise Refused("none", f"no file found for photo {photo_id}")

    # cameras

    def cmd_cameras(self) -> list[dict]:
        cams = self._conn().execute(
            "SELECT c.camera_id, c.label, c.clock_offset_s, c.joined_to, COUNT(p.photo_id) AS n "
            "FROM cameras c LEFT JOIN photos p USING (camera_id) GROUP BY c.camera_id ORDER BY c.camera_id"
        ).fetchall()
        labels = [c["label"] for c in cams]
        return [
            {
                "camera_id": c["camera_id"],
                "name": c["label"] if labels.count(c["label"]) == 1 else f"{c['label']} [{c['camera_id']}]",
                "photos": c["n"],
                "clock": f"{c['clock_offset_s']:g}",
                "joined_to": c["joined_to"],
            }
            for c in cams
        ]

    def cmd_apply_cameras(self, joins: dict[str, int | None], clocks: dict[str, str]) -> dict:
        """joins: camera -> the camera it is the same as, or None; clocks: camera -> clock fix as typed."""
        conn = self._conn()
        if self.importing:
            raise Refused("info", BUSY_CAMERAS)
        wanted = {int(cid): target for cid, target in joins.items()}
        try:
            seconds = {cid: float(clocks[str(cid)]) for cid, target in wanted.items() if target is None}
        except ValueError:
            raise Refused("error", BAD_SECONDS) from None
        try:
            joined = grouping.set_joins(conn, wanted)
        except ValueError as e:
            raise Refused("error", str(e)) from None
        for cid, value in seconds.items():
            grouping.set_clock_offset(conn, cid, value)
        if joined:
            grouping.run_grouping(conn, self.method, self._settings())
        return self._sheet()


def default_method() -> str:
    """what a new project groups by: time and the look model when it is installed, else time alone."""
    return LOOK_METHOD if looks.model_ready() else "time"


def main() -> int:
    # requests come in on a private copy of stdin, and stdin itself becomes NUL: on windows a thread waiting on a
    # pipe holds up other uses of it, and loading one of scipy's compiled modules hung while the reader waited
    inp = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, sys.stdin.fileno())
    os.close(null)
    sys.stdin = open(os.devnull, encoding="utf-8")
    # the pipe to the window gets only replies and events; anything else printed goes to stderr
    out = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    try:
        err = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        sys.stderr = open(os.devnull, "w")
        err = sys.stderr.fileno()
    os.dup2(err, sys.stdout.fileno())
    sys.stdout = sys.stderr
    gone = threading.Event()

    def send(msg: dict) -> None:
        if gone.is_set():
            return
        try:
            out.write(json.dumps(msg).encode("ascii") + b"\n")
            out.flush()
        except OSError:
            gone.set()  # the window has gone; its stdin end closes next

    try:
        Engine(send).run(inp)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
