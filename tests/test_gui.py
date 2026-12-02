import time
import tkinter as tk
from tkinter import ttk

import pytest

from second_shooter import grouping, gui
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
