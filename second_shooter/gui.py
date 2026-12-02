"""main window: a contact sheet of groups that fills in while the import runs.

keys: arrows move, page up/down jump, s splits the group at the current photo, m merges the
current group with the one above, n jumps to the next close call, f5 rescans the folder.
"""

from __future__ import annotations

import json
import math
import queue
import threading
import tkinter as tk
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from . import grouping, importer
from .grouping import Group, Settings
from .importer import ImportJob
from .project import Project, ProjectError

TILE = 168
PAD = 8
HEADER_H = 26
GROUP_GAP = 12
IMAGE_CACHE = 500
POLL_MS = 100
EVENTS_PER_POLL = 400
CURSOR = "#2f7de1"
CLOSE_CALL = "#f08c00"
MANUAL = "#7048e8"
SHEET_BG = "#26282b"
TEXT = "#d8d8d8"
OPEN_HINT = "Project > New... to choose a folder of photos, or Project > Open... for an existing project."


@dataclass
class PhotoInfo:
    photo_id: str
    sha256: str
    path: str
    copies: int
    when: str
    camera: str


REASONS = {
    "start": "first photo of its camera",
    "joined": "joined",
    "gap": "new group: gap",
    "span": "new group: span limit",
    "bits_prev": "new group: looks different from the previous photo",
    "bits_first": "new group: looks different from the group's first photo",
    "no_time": "a group of its own",
}


class ThumbLoader:
    """decodes thumbnails off the ui thread, newest request first."""

    def __init__(self):
        self.requests: queue.LifoQueue = queue.LifoQueue()
        self.results: queue.Queue = queue.Queue()
        self.pending: set[str] = set()
        threading.Thread(target=self._run, name="thumbs", daemon=True).start()

    def request(self, key: str, path: Path) -> None:
        if key not in self.pending:
            self.pending.add(key)
            self.requests.put((key, path))

    def _run(self) -> None:
        while True:
            key, path = self.requests.get()
            try:
                with Image.open(path) as im:
                    im.draft("RGB", (TILE, TILE))
                    im = im.convert("RGB")
                    im.thumbnail((TILE, TILE))
            except Exception:
                im = None
            self.results.put((key, im))


class App:
    def __init__(self, root: tk.Tk, project_folder: Path | None = None):
        # loads while the user picks a folder, so the first photo of an import is not held up by it
        threading.Thread(target=importer.warm_up, name="warm-up", daemon=True).start()
        self.root = root
        self.project: Project | None = None
        self.job: ImportJob | None = None
        self.photos: dict[str, PhotoInfo] = {}
        self.sheet: list[Group] = []
        self.incoming: list[str] = []
        self.members: dict[str, grouping.Member] = {}
        self.close_calls: dict[str, str] = {}
        self.cursor: str | None = None
        self.items: list[tuple[float, str, object]] = []
        self.ys: list[float] = []
        self.pos: dict[str, tuple[float, float]] = {}
        self.order: list[str] = []
        self.group_of: dict[str, int] = {}
        self.shown: list[Group] = []
        self.importing = False
        self.total_h = 0.0
        self.import_total = 0
        self.import_done = 0
        self.failed = 0
        self.images: OrderedDict[str, ImageTk.PhotoImage] = OrderedDict()
        self.loader = ThumbLoader()
        self._redraw_queued = False
        self.method = tk.StringVar(value="time+phash")

        root.title("Second Shooter")
        root.geometry("1280x820")
        root.minsize(480, 320)
        self._build()
        root.protocol("WM_DELETE_WINDOW", self.quit)
        root.after(POLL_MS, self._poll)
        if project_folder is not None:
            self.open_project(project_folder)
        else:
            self._hint(OPEN_HINT)

    # building

    def _build(self) -> None:
        menu = tk.Menu(self.root)
        m = tk.Menu(menu, tearoff=False)
        m.add_command(label="New...", command=self.new_project, accelerator="Ctrl+N")
        m.add_command(label="Open...", command=self.ask_open_project, accelerator="Ctrl+O")
        m.add_separator()
        m.add_command(label="Quit", command=self.quit)
        menu.add_cascade(label="Project", menu=m)
        m = tk.Menu(menu, tearoff=False)
        m.add_command(label="Rescan folder", command=self.start_import, accelerator="F5")
        m.add_command(label="Stop import", command=self.stop_import)
        m.add_command(label="Failed files...", command=self.show_failed)
        menu.add_cascade(label="Import", menu=m)
        m = tk.Menu(menu, tearoff=False)
        m.add_command(label="Split here", command=self.split_here, accelerator="S")
        m.add_command(label="Merge with group above", command=self.merge_up, accelerator="M")
        m.add_command(label="Next close call", command=self.next_close_call, accelerator="N")
        m.add_separator()
        m.add_radiobutton(label="Group by time only", variable=self.method, value="time", command=self.regroup)
        m.add_radiobutton(
            label="Group by time and look (perceptual hash)", variable=self.method, value="time+phash",
            command=self.regroup,
        )
        m.add_command(label="Regroup now", command=self.regroup)
        menu.add_cascade(label="Groups", menu=m)
        m = tk.Menu(menu, tearoff=False)
        m.add_command(label="Clocks and joins...", command=self.show_cameras)
        menu.add_cascade(label="Cameras", menu=m)
        self.root.config(menu=menu)

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, background=SHEET_BG, highlightthickness=0, yscrollincrement=20)
        self.scroll = ttk.Scrollbar(body, orient="vertical", command=self._yview)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        bar = ttk.Frame(self.root, padding=(8, 3))
        bar.pack(side="bottom", fill="x", before=body)
        self.status = ttk.Label(bar, text="")
        self.status.pack(fill="x")
        self.detail = ttk.Label(bar, text="", foreground="#555555")
        self.detail.pack(fill="x")

        self.canvas.bind("<Configure>", lambda e: self.relayout())
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-1>", self._click)
        keys = {
            "<Left>": lambda e: self.move(-1), "<Right>": lambda e: self.move(1),
            "<Up>": lambda e: self.move_row(-1), "<Down>": lambda e: self.move_row(1),
            "<Prior>": lambda e: self.move_group(-1), "<Next>": lambda e: self.move_group(1),
            "<Home>": lambda e: self.move_to(0), "<End>": lambda e: self.move_to(-1),
            "s": lambda e: self.split_here(), "m": lambda e: self.merge_up(), "n": lambda e: self.next_close_call(),
            "<F5>": lambda e: self.start_import(),
            "<Control-n>": lambda e: self.new_project(), "<Control-o>": lambda e: self.ask_open_project(),
        }
        for seq, fn in keys.items():
            self.root.bind(seq, fn)

    def _hint(self, text: str) -> None:
        self.canvas.delete("all")
        self.canvas.create_text(24, 24, text=text, anchor="nw", fill=TEXT, font=("Segoe UI", 12))

    # projects

    def new_project(self) -> None:
        source = filedialog.askdirectory(title="Choose the folder of photos (it is only read, never changed)")
        if not source:
            return
        folder = filedialog.askdirectory(
            title="Choose or create an empty folder for the project (not inside the photo folder)",
            initialdir=str(Path(source).parent),
        )
        if not folder:
            return
        try:
            project = Project.create(Path(folder), Path(source))
        except ProjectError as e:
            messagebox.showerror("Second Shooter", str(e))
            return
        project.close()
        self.open_project(Path(folder))

    def ask_open_project(self) -> None:
        folder = filedialog.askdirectory(title="Choose a project folder")
        if folder:
            self.open_project(Path(folder))

    def open_project(self, folder: Path) -> None:
        self.stop_import(wait=True)
        self.job = None
        self.importing = False
        if self.project is not None and self.project.folder == Path(folder).resolve():
            # this window holds the project's lock; let go of it before opening the project again
            self.project.close()
            self.project = None
        try:
            project = Project.open(folder)
        except ProjectError as e:
            messagebox.showerror("Second Shooter", str(e))
            if self.project is None:
                self._hint(OPEN_HINT)
            return
        if self.project is not None:
            self.project.close()
        self.project = project
        self.root.title(f"Second Shooter - {project.source.name}")
        self.cursor = None
        self.images.clear()
        self.failed = project.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'failed'").fetchone()[0]
        run = project.conn.execute("SELECT method FROM grouping_runs WHERE active = 1").fetchone()
        if run:
            self.method.set(run["method"])
        self.reload()
        if not project.source.is_dir():
            messagebox.showwarning("Second Shooter", f"The photo folder is not available:\n{project.source}")
            return
        self.start_import()

    # import

    def start_import(self) -> None:
        if self.project is None or self.importing:
            return
        self.importing = True
        self.incoming = []
        self.import_total = self.import_done = 0
        self.job = ImportJob(self.project).start()
        self._update_status()

    def stop_import(self, wait: bool = False) -> None:
        if self.job and self.job.running:
            self.job.stop()
            if wait:
                self.job.join(10)

    def _poll(self) -> None:
        changed = False
        if self.job is not None:
            for _ in range(EVENTS_PER_POLL):
                try:
                    kind, data = self.job.events.get_nowait()
                except queue.Empty:
                    break
                changed |= self._on_event(kind, data)
        drew = False
        while True:
            try:
                key, im = self.loader.results.get_nowait()
            except queue.Empty:
                break
            self.loader.pending.discard(key)
            if im is not None:
                self.images[key] = ImageTk.PhotoImage(im)
                self.images.move_to_end(key)
                drew = True
        while len(self.images) > IMAGE_CACHE:
            self.images.popitem(last=False)
        if changed:
            self.relayout()
        elif drew:
            self.queue_redraw()
        self.root.after(POLL_MS, self._poll)

    def _on_event(self, kind: str, data: dict) -> bool:
        if kind == "start":
            self.import_total = data["total"]
            self.failed = 0
        elif kind == "progress":
            self.import_done = data["done"]
        elif kind == "photo":
            pid = data["photo_id"]
            if pid not in self.photos:
                info = self._load_photo(pid)
                if info is not None:
                    self.photos[pid] = info
                    self.incoming.append(pid)
                    self._update_status()
                    return True
        elif kind == "failed":
            self.failed += 1
        elif kind == "done":
            self.importing = False
            self._import_finished(data["summary"])
            return False
        elif kind == "error":
            self.importing = False
            self.incoming = []
            self.reload()
            messagebox.showerror("Second Shooter", f"The import stopped:\n{data['error']}")
        self._update_status()
        return False

    def _import_finished(self, summary) -> None:
        conn = self.project.conn
        if summary.new or summary.changed or summary.missing or grouping.active_grouping(conn) is None:
            grouping.run_grouping(conn, self.method.get(), self._settings())
        self.incoming = []
        self.reload()
        if summary.failed:
            self.status.config(text=self.status.cget("text") + "  (Import > Failed files... to see them)")

    # data

    def _photo_query(self, where: str = "", args: tuple = ()):
        return self.project.conn.execute(
            "SELECT p.photo_id, p.sha256, p.dt_original, p.subsec, COALESCE(j.label, c.label) AS label, "
            "MIN(f.rel_path) AS path, COUNT(f.rel_path) AS copies "
            "FROM photos p JOIN cameras c USING (camera_id) LEFT JOIN cameras j ON j.camera_id = c.joined_to "
            "JOIN files f ON f.photo_id = p.photo_id AND f.status = 'ok' "
            f"{where} GROUP BY p.photo_id",
            args,
        )

    @staticmethod
    def _info(r) -> PhotoInfo:
        when = "no capture time"
        if r["dt_original"]:
            when = r["dt_original"][11:19] + (f".{r['subsec']}" if r["subsec"] else "")
        return PhotoInfo(r["photo_id"], r["sha256"], r["path"], r["copies"], when, r["label"])

    def _load_photo(self, pid: str) -> PhotoInfo | None:
        row = self._photo_query("WHERE p.photo_id = ?", (pid,)).fetchone()
        return self._info(row) if row else None

    def _settings(self) -> Settings:
        conn = self.project.conn
        row = conn.execute("SELECT settings FROM grouping_runs WHERE active = 1").fetchone()
        return Settings(**json.loads(row["settings"])) if row else Settings()

    def reload(self) -> None:
        if self.project is None:
            return
        conn = self.project.conn
        self.photos = {r["photo_id"]: self._info(r) for r in self._photo_query()}
        gid = grouping.active_grouping(conn)
        self.members = {m.photo_id: m for m in grouping.stored_members(conn, gid)} if gid else {}
        manual = {r[0] for r in conn.execute("SELECT photo_id FROM manual_groups")}
        self.close_calls = {
            b: why for a, b, why in grouping.uncertain_neighbours(conn, gid) if b not in manual
        }
        self.sheet = grouping.effective_groups(conn, gid)
        self.relayout()
        self._update_status()

    # layout and drawing

    def _groups_shown(self) -> list[Group]:
        if not self.incoming:
            return self.sheet
        placed = {pid for g in self.sheet for pid in g.photo_ids}
        fresh = [pid for pid in self.incoming if pid not in placed]
        return self.sheet + ([Group(("incoming",), fresh, False)] if fresh else [])

    def relayout(self) -> None:
        if self.project is None:
            return
        width = max(self.canvas.winfo_width(), TILE + 2 * PAD)
        cols = max(1, (width - PAD) // (TILE + PAD))
        self.items, self.pos, self.order, self.group_of = [], {}, [], {}
        self.shown = self._groups_shown()
        y = PAD
        for gi, g in enumerate(self.shown):
            self.items.append((y, "header", gi))
            y += HEADER_H
            for i, pid in enumerate(g.photo_ids):
                r, c = divmod(i, cols)
                x, ty = PAD + c * (TILE + PAD), y + r * (TILE + PAD)
                self.pos[pid] = (x, ty)
                self.order.append(pid)
                self.group_of[pid] = gi
                self.items.append((ty, "tile", pid))
            y += math.ceil(len(g.photo_ids) / cols) * (TILE + PAD) + GROUP_GAP
        self.total_h = y
        self.ys = [it[0] for it in self.items]
        self.canvas.configure(scrollregion=(0, 0, width, max(y, self.canvas.winfo_height())))
        if self.cursor not in self.pos:
            self.cursor = self.order[0] if self.order else None
        self.redraw()
        self._update_detail()

    def _header_text(self, g: Group) -> str:
        if g.key == ("incoming",):
            return f"Importing: {len(g.photo_ids)} new photos (grouped when the import ends)"
        infos = [self.photos[p] for p in g.photo_ids if p in self.photos]
        cams = sorted({i.camera for i in infos})
        when = next((i.when for i in infos if i.when != "no capture time"), "no capture time")
        parts = [f"{len(g.photo_ids)} photo" + ("s" if len(g.photo_ids) != 1 else ""), when, " + ".join(cams)]
        if g.manual:
            parts.append("set by you")
        return "   ·   ".join(parts)

    def queue_redraw(self) -> None:
        if not self._redraw_queued:
            self._redraw_queued = True
            self.root.after_idle(self.redraw)

    def redraw(self) -> None:
        self._redraw_queued = False
        c = self.canvas
        c.delete("all")
        if not self.items:
            if self.project is not None:
                self._hint("Importing..." if self.importing else "No photos in this folder.")
            return
        top = c.canvasy(0)
        bottom = top + c.winfo_height()
        i0 = bisect_left(self.ys, top - TILE - PAD)
        i1 = bisect_right(self.ys, bottom)
        width = c.winfo_width()
        for y, kind, data in self.items[i0:i1]:
            if kind == "header":
                g = self.shown[data]
                c.create_line(PAD, y + 2, width - PAD, y + 2, fill="#44474b")
                c.create_text(
                    PAD, y + 6, text=self._header_text(g), anchor="nw",
                    fill=MANUAL if g.manual else TEXT, font=("Segoe UI", 9),
                )
            else:
                self._draw_tile(data)

    def _draw_tile(self, pid: str) -> None:
        c = self.canvas
        x, y = self.pos[pid]
        info = self.photos.get(pid)
        tag = f"p:{pid}"
        c.create_rectangle(x, y, x + TILE, y + TILE, fill="#1b1c1e", outline="#3a3d41", tags=(tag,))
        if info is not None:
            img = self.images.get(info.sha256)
            if img is not None:
                self.images.move_to_end(info.sha256)
                c.create_image(x + TILE / 2, y + TILE / 2, image=img, tags=(tag,))
            else:
                self.loader.request(info.sha256, self.project.thumb_path(info.sha256))
            if info.copies > 1:
                c.create_text(x + TILE - 4, y + 4, text=f"x{info.copies}", anchor="ne", fill="white", tags=(tag,))
        if pid in self.close_calls:
            c.create_rectangle(x - 5, y, x - 2, y + TILE, fill=CLOSE_CALL, outline="", tags=(tag,))
        if pid == self.cursor:
            c.create_rectangle(x - 1, y - 1, x + TILE + 1, y + TILE + 1, outline=CURSOR, width=3)

    def _yview(self, *args) -> None:
        self.canvas.yview(*args)
        self.queue_redraw()

    def _wheel(self, event) -> None:
        self.canvas.yview_scroll(int(-event.delta / 120) * 4, "units")
        self.queue_redraw()

    def _click(self, event) -> None:
        for item in self.canvas.find_withtag("current"):
            for tag in self.canvas.gettags(item):
                if tag.startswith("p:"):
                    self.set_cursor(tag[2:])
                    return

    # cursor

    def set_cursor(self, pid: str | None) -> None:
        if pid is None or pid not in self.pos:
            return
        self.cursor = pid
        x, y = self.pos[pid]
        top = self.canvas.canvasy(0)
        height = self.canvas.winfo_height()
        if y - HEADER_H < top:
            self.canvas.yview_moveto(max(0.0, (y - HEADER_H - PAD) / max(self.total_h, 1)))
        elif y + TILE > top + height:
            self.canvas.yview_moveto((y + TILE + PAD - height) / max(self.total_h, 1))
        self.redraw()
        self._update_detail()

    def move(self, step: int) -> None:
        if self.cursor in self.pos:
            i = self.order.index(self.cursor)
            self.set_cursor(self.order[max(0, min(len(self.order) - 1, i + step))])

    def move_row(self, step: int) -> None:
        if self.cursor not in self.pos:
            return
        x, y = self.pos[self.cursor]
        ys = [self.pos[p][1] for p in self.order if (self.pos[p][1] - y) * step > 0]
        if not ys:
            return
        ny = min(ys) if step > 0 else max(ys)
        same_row = [p for p in self.order if self.pos[p][1] == ny]
        self.set_cursor(min(same_row, key=lambda p: abs(self.pos[p][0] - x)))

    def move_group(self, step: int) -> None:
        if self.cursor in self.group_of:
            gi = max(0, min(len(self.shown) - 1, self.group_of[self.cursor] + step))
            self.set_cursor(self.shown[gi].photo_ids[0])

    def move_to(self, index: int) -> None:
        if self.order:
            self.set_cursor(self.order[index])

    # editing

    def _editable(self) -> bool:
        if self.project is None or self.cursor is None:
            return False
        if self.importing:
            self.status.config(text="Wait for the import to finish before changing groups.")
            return False
        return True

    def split_here(self) -> None:
        if not self._editable():
            return
        try:
            grouping.split(self.project.conn, self.cursor)
        except ValueError:
            self.root.bell()
            return
        self.reload()

    def merge_up(self) -> None:
        if not self._editable():
            return
        gi = self.group_of.get(self.cursor, 0)
        if gi == 0:
            self.root.bell()
            return
        grouping.merge(self.project.conn, [self.cursor, self.shown[gi - 1].photo_ids[0]])
        self.reload()

    def next_close_call(self) -> None:
        if not self.order:
            return
        start = self.order.index(self.cursor) if self.cursor in self.pos else -1
        n = len(self.order)
        for k in range(1, n + 1):
            pid = self.order[(start + k) % n]
            if pid in self.close_calls:
                self.set_cursor(pid)
                return
        self.root.bell()

    def regroup(self) -> None:
        if self.project is None:
            return
        if self.importing:
            self.status.config(text="Wait for the import to finish before regrouping.")
            return
        grouping.run_grouping(self.project.conn, self.method.get(), self._settings())
        self.reload()

    # status

    def _update_status(self) -> None:
        if self.project is None:
            self.status.config(text="")
            return
        parts = []
        if self.importing:
            parts.append(f"Importing {self.import_done} / {self.import_total}")
        parts.append(f"{len(self.photos)} photos")
        if not self.incoming:
            parts.append(f"{len(self.sheet)} groups")
            n = len(self.close_calls)
            parts.append(f"{n} close call{'' if n == 1 else 's'} (N)")
        if self.failed:
            parts.append(f"{self.failed} could not be read")
        self.status.config(text="   ·   ".join(parts))
        self._update_detail()

    def _update_detail(self) -> None:
        info = self.photos.get(self.cursor) if self.cursor else None
        if info is None:
            self.detail.config(text="")
            return
        parts = [info.path, info.when, info.camera]
        m = self.members.get(info.photo_id)
        if m is not None:
            text = REASONS.get(m.reason, m.reason)
            if m.gap_s is not None:
                text += f" (gap {m.gap_s:.2f} s, look {m.bits_prev}/{m.bits_first} bits)"
            parts.append(text)
        if info.photo_id in self.close_calls:
            parts.append("close call: " + self.close_calls[info.photo_id])
        self.detail.config(text="   ·   ".join(parts))

    # dialogs

    def show_failed(self) -> None:
        if self.project is None:
            return
        rows = self.project.conn.execute(
            "SELECT rel_path, error FROM files WHERE status = 'failed' ORDER BY rel_path"
        ).fetchall()
        win = tk.Toplevel(self.root)
        win.title("Files that could not be read")
        win.geometry("760x320")
        text = tk.Text(win, wrap="none")
        text.pack(fill="both", expand=True)
        text.insert("end", "\n".join(f"{r['rel_path']}    {r['error']}" for r in rows) or "None.")
        text.config(state="disabled")

    def show_cameras(self) -> tk.Toplevel | None:
        if self.project is None:
            return None
        conn = self.project.conn
        cams = conn.execute(
            "SELECT c.camera_id, c.label, c.clock_offset_s, c.joined_to, COUNT(p.photo_id) AS n "
            "FROM cameras c LEFT JOIN photos p USING (camera_id) GROUP BY c.camera_id ORDER BY c.camera_id"
        ).fetchall()
        labels = [c["label"] for c in cams]
        name = {
            c["camera_id"]: c["label"] if labels.count(c["label"]) == 1 else f"{c['label']} [{c['camera_id']}]"
            for c in cams
        }
        by_name = {v: k for k, v in name.items()}
        own = {c["camera_id"]: f"{c['clock_offset_s']:g}" for c in cams}

        win = tk.Toplevel(self.root)
        win.title("Cameras")
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Clock fix: seconds to add to a camera's capture times so the cameras line up.\n"
                 "Find one moment two cameras both caught and enter the difference.\n\n"
                 "Same camera as: when one camera shows up twice (no serial number, photos in two folders),\n"
                 "join it to the other one. They then share one clock fix and their bursts are grouped together.",
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))
        for col, head in enumerate(("Camera", "Photos", "Clock fix (s)", "Same camera as")):
            ttk.Label(frame, text=head, font=("Segoe UI", 9, "bold")).grid(row=1, column=col, sticky="w", padx=(0, 12))
        clocks: dict[int, tk.StringVar] = {}
        boxes: dict[int, ttk.Combobox] = {}
        entries: dict[int, ttk.Entry] = {}

        def follow(cid: int) -> None:
            """a joined camera shows the clock fix of the camera it is joined to, greyed out."""
            target = by_name.get(boxes[cid].get())
            if target is None:
                entries[cid].state(["!disabled"])
                clocks[cid].set(own[cid])
            else:
                entries[cid].state(["disabled"])
                clocks[cid].set(clocks[target].get() if target in clocks else own[target])

        for i, cam in enumerate(cams, start=2):
            cid = cam["camera_id"]
            ttk.Label(frame, text=name[cid]).grid(row=i, column=0, sticky="w", padx=(0, 12), pady=1)
            ttk.Label(frame, text=f"{cam['n']} photos").grid(row=i, column=1, sticky="w", padx=(0, 12))
            clocks[cid] = tk.StringVar(value=own[cid])
            entries[cid] = ttk.Entry(frame, textvariable=clocks[cid], width=12)
            entries[cid].grid(row=i, column=2, sticky="w", padx=(0, 12))
            entries[cid].bind("<KeyRelease>", lambda e: [follow(c) for c in boxes if by_name.get(boxes[c].get())])
            others = [name[c["camera_id"]] for c in cams if c["camera_id"] != cid]
            boxes[cid] = ttk.Combobox(frame, state="readonly", width=32, values=["—"] + others)
            boxes[cid].set(name[cam["joined_to"]] if cam["joined_to"] in name else "—")
            boxes[cid].grid(row=i, column=3, sticky="w")
            boxes[cid].bind("<<ComboboxSelected>>", lambda e, cid=cid: follow(cid))
        for cid in boxes:
            follow(cid)

        def apply() -> None:
            if self.importing:
                messagebox.showinfo(
                    "Second Shooter", "Wait for the import to finish, then press Apply again.", parent=win
                )
                return
            joins = {cid: by_name.get(box.get()) for cid, box in boxes.items()}
            try:
                seconds = {cid: float(clocks[cid].get()) for cid, target in joins.items() if target is None}
            except ValueError:
                messagebox.showerror("Second Shooter", "Enter a number of seconds, e.g. -90 or 12.5", parent=win)
                return
            try:
                joined = grouping.set_joins(conn, joins)
            except ValueError as e:
                messagebox.showerror("Second Shooter", str(e), parent=win)
                return
            for cid, value in seconds.items():
                grouping.set_clock_offset(conn, cid, value)
            win.destroy()
            if joined:
                grouping.run_grouping(conn, self.method.get(), self._settings())
            self.reload()

        ttk.Button(frame, text="Apply", command=apply).grid(row=len(cams) + 2, column=3, sticky="e", pady=(10, 0))
        return win

    def quit(self) -> None:
        self.stop_import(wait=True)
        if self.project is not None:
            self.project.close()
        self.root.destroy()


def run(project_folder: Path | None = None) -> None:
    root = tk.Tk()
    App(root, project_folder)
    root.mainloop()
