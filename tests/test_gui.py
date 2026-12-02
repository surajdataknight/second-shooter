import threading
import time
import tkinter as tk
from tkinter import ttk

import pytest

from second_shooter import grouping, gui, importer
from second_shooter.gui import App
from second_shooter.project import Project

from .conftest import one_body_two_folders


@pytest.fixture
def root():
    try:
        r = tk.Tk()
    except tk.TclError as e:
        pytest.skip(f"no display: {e}")
    r.withdraw()
    yield r
    try:
        r.destroy()
    except tk.TclError:
        pass


def pump(root, app, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        if not app.importing:
            return
        time.sleep(0.02)
    raise AssertionError("import did not finish")


def test_window_imports_groups_and_edits(root, project, shoot):
    folder = project.folder
    project.close()
    app = App(root, folder)
    assert app.importing
    pump(root, app)
    assert len(app.photos) == len(shoot.truth) - len(shoot.copies)
    assert set(app.order) == set(app.photos)
    assert app.failed == len(shoot.broken)
    assert grouping.active_grouping(app.project.conn) is not None
    assert app.close_calls

    ids = dict(app.project.conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))
    q2 = ids["cardA/DSC_0052.jpg"]
    groups_before = len(app.sheet)
    app.set_cursor(q2)
    app.split_here()
    assert len(app.sheet) == groups_before + 1
    assert app.sheet[app.group_of[q2]].manual
    app.set_cursor(q2)
    app.merge_up()
    assert len(app.sheet) == groups_before

    runs = app.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0]
    app.open_project(folder)
    pump(root, app)
    assert app.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0] == runs
    assert len(app.sheet) == groups_before
    app.quit()


def pictures(app):
    return [i for i in app.canvas.find_all() if app.canvas.type(i) == "image"]


def test_first_photo_shows_while_the_rest_is_still_being_read(root, project, shoot, monkeypatch):
    # every file but the first waits until the end of the test, and no batch is due for an hour,
    # so a picture can only show if the first photo is committed on its own
    first = importer.scan(shoot.root)[0].rel_path
    gate = threading.Event()
    read_entry = importer.read_entry

    def held(entry, *args):
        if entry.rel_path != first:
            gate.wait(30)
        return read_entry(entry, *args)

    monkeypatch.setattr(importer, "read_entry", held)
    monkeypatch.setattr(importer, "COMMIT_EVERY_S", 3600)
    folder = project.folder
    project.close()
    app = App(root, folder)
    # the root is withdrawn, so give the sheet a window-sized area to draw in
    app.canvas.winfo_width = lambda: 1280
    app.canvas.winfo_height = lambda: 760
    try:
        end = time.time() + 20
        while not pictures(app) and time.time() < end:
            root.update()
            time.sleep(0.01)
        assert app.importing
        assert len(app.photos) == 1 and len(pictures(app)) == 1
    finally:
        gate.set()
    pump(root, app)
    assert len(app.photos) == len(shoot.truth) - len(shoot.copies)
    app.quit()


def test_window_loads_the_hash_library_at_start(root, monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(importer, "warm_up", called.set)
    app = App(root)
    assert called.wait(5)
    app.quit()


def test_window_refuses_a_project_open_elsewhere(root, project, monkeypatch):
    shown = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg, **kw: shown.append(msg))
    app = App(root, project.folder)
    assert shown == ["this project is already open in another window"]
    assert app.project is None and not app.importing
    assert any("Project > New" in app.canvas.itemcget(i, "text") for i in app.canvas.find_all())
    app.quit()


def dialog_rows(win):
    """camera label -> (clock entry, 'same camera as' box), read off the dialog's grid."""
    kids = win.winfo_children()[0].winfo_children()
    row = lambda w: int(w.grid_info()["row"])  # noqa: E731
    label = {row(w): w.cget("text") for w in kids if isinstance(w, ttk.Label) and w.grid_info()["column"] == 0}
    entry = {row(w): w for w in kids if isinstance(w, ttk.Entry) and not isinstance(w, ttk.Combobox)}
    box = {row(w): w for w in kids if isinstance(w, ttk.Combobox)}
    apply = next(w for w in kids if isinstance(w, ttk.Button))
    return {label[r]: (entry[r], box[r]) for r in box}, apply


def test_cameras_dialog_joins_one_body_and_regroups(root, tmp_path, monkeypatch):
    src = tmp_path / "photos"
    one_body_two_folders(src)
    Project.create(tmp_path / "project", src).close()
    app = App(root, tmp_path / "project")
    pump(root, app)
    assert sorted(len(g.photo_ids) for g in app.sheet) == [3, 3]
    shown = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, msg, **kw: shown.append(msg))

    win = app.show_cameras()
    rows, apply = dialog_rows(win)
    entry, box = rows["Twin (cam1/portraits)"]
    box.set("Twin (cam1/ceremony)")
    box.event_generate("<<ComboboxSelected>>")
    root.update()
    assert entry.instate(["disabled"])

    app.importing = True  # nothing changes while an import runs
    apply.invoke()
    assert shown and "Wait for the import" in shown[0]
    assert grouping.camera_lanes(app.project.conn) == {1: 1, 2: 2}
    app.importing = False

    runs = app.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0]
    apply.invoke()
    assert not win.winfo_exists()
    assert app.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0] == runs + 1
    assert [len(g.photo_ids) for g in app.sheet] == [6]
    assert app._header_text(app.sheet[0]).endswith("Twin (cam1/ceremony)")
    app.quit()
