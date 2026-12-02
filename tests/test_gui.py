import time
import tkinter as tk

import pytest

from second_shooter import grouping
from second_shooter.gui import App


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
