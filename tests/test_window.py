"""the electron window, driven for real.

app/build/test/drive.js starts the window the way the app does (hidden), with the real engine as its child,
sends key and mouse input, clicks menu items, answers its dialogs and writes what the page showed to a json
file. the window must be installed (cd app; npm ci); these tests build it first, so they test the current code.
"""

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from second_shooter import grouping, importer
from second_shooter.__main__ import APP, WindowMissing, electron_path
from second_shooter.project import Project, ProjectError

from .conftest import one_body_two_folders

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the app is built for windows")

ENGINE = [sys.executable, "-u", "-m", "second_shooter.engine"]


@pytest.fixture(scope="session")
def electron() -> Path:
    try:
        exe = electron_path()
    except WindowMissing as e:
        pytest.fail(str(e))
    npm = shutil.which("npm")
    if npm is None:
        pytest.fail("npm is not on PATH; the window tests build the window first")
    built = subprocess.run([npm, "run", "build"], cwd=APP, capture_output=True, text=True)
    if built.returncode != 0:
        pytest.fail(f"the window does not build:\n{built.stdout}\n{built.stderr}")
    return exe


def drive_args(tmp_path: Path, scenario: str, project, engine=None, **extra) -> tuple[Path, Path]:
    engine = engine or ENGINE
    out = tmp_path / f"{scenario}.json"
    args = {
        "scenario": scenario, "out": str(out), "userData": str(tmp_path / "electron-data"),
        "engine": {"file": engine[0], "args": engine[1:], "cwd": str(APP.parent)},
        "project": None if project is None else str(project), **extra,
    }
    argfile = tmp_path / f"{scenario}.args.json"
    argfile.write_text(json.dumps(args), encoding="utf-8")
    return argfile, out


def window_env() -> dict:
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    return env


def drive(electron: Path, tmp_path: Path, scenario: str, project, engine=None, **extra) -> dict:
    argfile, out = drive_args(tmp_path, scenario, project, engine, **extra)
    proc = subprocess.run(
        [str(electron), str(APP / "build" / "test" / "drive.js"), f"--args={argfile}"],
        env=window_env(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )
    assert out.exists(), f"the window wrote nothing (exit {proc.returncode}):\n{proc.stderr[-3000:]}"
    result = json.loads(out.read_text(encoding="utf-8"))
    assert "error" not in result, f"{result['error']}\n{result.get('at_error')}\n{proc.stderr[-3000:]}"
    result["exit"] = proc.returncode
    return result


def groups_in(status: str) -> int:
    return int(re.search(r"(\d+) groups", status).group(1))


def photo_id_of(path: Path) -> str:
    # the importer's id: the start of the content fingerprint (longer only on a clash)
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def test_window_imports_groups_and_edits(electron, project, shoot, tmp_path):
    folder = project.folder
    project.close()
    q2 = photo_id_of(shoot.root / "cardA/DSC_0052.jpg")
    r = drive(electron, tmp_path, "sheet", folder, target=q2, folders=[str(folder)])
    assert r["exit"] == 0

    with_project = Project.open(folder)  # the window let go of the project when it closed
    try:
        conn = with_project.conn
        ids = dict(conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))
        assert ids["cardA/DSC_0052.jpg"] == q2
        groups = grouping.effective_groups(conn)
        runs = conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0]
        manual = conn.execute("SELECT COUNT(*) FROM manual_groups").fetchone()[0]
    finally:
        with_project.close()

    # every readable photo shows once, in the engine's group order
    expected = len(shoot.truth) - len(shoot.copies)
    first, order = r["first"], r["scan"]["order"]
    assert f"{expected} photos" in first["status"]
    assert f"{len(shoot.broken)} could not be read" in first["status"]
    assert order == [pid for g in groups for pid in g.photo_ids]
    assert len(order) == len(set(order)) == expected == len(set(ids.values()))
    assert groups_in(first["status"]) == len(groups) == len(r["scan"]["headers"])
    # the cursor stays on the first photo the import showed, as in the old window
    assert first["cursor"] == ids[importer.scan(shoot.root)[0].rel_path] and first["state"] == "idle"

    m = r["moves"]
    assert m["home"] == order[0] and m["right"] == order[1]
    assert m["pagedown"] == groups[1].photo_ids[0]
    assert order.index(m["down"]) > order.index(m["pagedown"])
    assert m["end"] == order[-1]
    assert m["next_close_call_marked"] == "true" and order.index(m["next_close_call"]) > 0
    assert m["click"] == order[2]
    assert m["merge_first_beeps"] == "1"

    e = r["edit"]
    n = len(groups)
    assert e["before"]["cursor"] == q2
    assert e["groups"] == [n, n + 1, n]
    assert e["splitHeader"]["manual"] and e["splitHeader"]["starts"]
    assert e["split"]["detail"].startswith("cardA/DSC_0052.jpg")  # the cursor stays on the photo
    assert manual > 0  # split and merge pin their photos

    assert r["failed"]["open"]
    lines = r["failed"]["text"].splitlines()
    assert len(lines) == len(shoot.broken) and all(any(b in line for line in lines) for b in shoot.broken)
    assert groups_in(r["keyInDialog"]) == n

    # reopening rescans without regrouping: still the one grouping run of the first import
    assert r["asked"] == ["Choose a project folder"]
    assert r["reopened"]["state"] == "idle" and groups_in(r["reopened"]["status"]) == n
    assert runs == 1
    assert r["messages"] == []


def test_first_photo_shows_while_the_rest_is_still_being_read(electron, project, shoot, tmp_path):
    first = importer.scan(shoot.root)[0].rel_path
    gate = tmp_path / "gate"
    folder = project.folder
    project.close()
    held = [sys.executable, "-u", "-m", "tests.held_engine", str(gate), first]
    r = drive(electron, tmp_path, "first_photo", folder, engine=held, gate=str(gate))
    early = r["early"]
    assert early["state"] == "importing"
    assert early["tiles"] == 1 and early["pictures"] == 1
    assert re.search(r"(^|\s)1 photos", early["status"])
    assert f"{len(shoot.truth) - len(shoot.copies)} photos" in r["done"]["status"]


def test_window_refuses_a_project_open_elsewhere(electron, project, tmp_path):
    r = drive(electron, tmp_path, "refused", project.folder)
    assert r["messages"] == [{"type": "error", "text": "this project is already open in another window"}]
    assert r["view"]["state"] == "none" and "Project > New" in r["view"]["hint"]
    assert r["view"]["status"] == "" and r["view"]["tiles"] == 0


def test_cameras_dialog_joins_one_body_and_regroups(electron, tmp_path):
    src = tmp_path / "photos"
    one_body_two_folders(src)
    Project.create(tmp_path / "project", src).close()
    r = drive(electron, tmp_path, "cameras", tmp_path / "project",
              join=["Twin (cam1/portraits)", "Twin (cam1/ceremony)"])
    assert [h["text"].split(" ")[0] for h in r["before"]["headers"]] == ["3", "3"]
    d = r["dialog"]
    assert d["open"] and d["names"] == ["Twin (cam1/ceremony)", "Twin (cam1/portraits)"]
    assert d["disabled"] and d["shows"] == d["theirs"]
    headers = r["after"]["headers"]
    assert len(headers) == 1 and headers[0]["text"].startswith("6 photos")
    assert headers[0]["text"].endswith("Twin (cam1/ceremony)")
    p = Project.open(tmp_path / "project")
    try:
        assert grouping.camera_lanes(p.conn) == {1: 1, 2: 1}
        assert p.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0] == 2
    finally:
        p.close()


def test_menu_items_and_their_keys(electron, shoot, tmp_path):
    folder = tmp_path / "new-project"
    r = drive(electron, tmp_path, "menus", None, folders=[str(shoot.root), str(folder)])
    assert r["empty"]["state"] == "none" and "Project > New" in r["empty"]["hint"]
    assert r["asked"] == [
        "Choose the folder of photos (it is only read, never changed)",
        "Choose or create an empty folder for the project (not inside the photo folder)",
        "Choose a project folder",
    ]
    expected = len(shoot.truth) - len(shoot.copies)
    assert r["created"]["title"] == "Second Shooter - photos"
    assert f"{expected} photos" in r["created"]["status"]
    assert r["radio_at_start"] == {"time": False, "phash": True}
    assert r["time"]["radio"] == {"time": True, "phash": False}
    assert r["phash"]["radio"] == {"time": False, "phash": True}
    assert groups_in(r["phash"]["status"]) == groups_in(r["created"]["status"])
    assert groups_in(r["time"]["status"]) < groups_in(r["phash"]["status"])  # time alone merges more
    assert r["cancelled"]["status"] == r["phash"]["status"]
    assert r["messages"] == []
    p = Project.open(folder)
    try:
        runs = [x[0] for x in p.conn.execute("SELECT status FROM import_runs ORDER BY run_id")]
        methods = [x[0] for x in p.conn.execute("SELECT method FROM grouping_runs ORDER BY grouping_id")]
    finally:
        p.close()
    assert runs == ["done", "done"]  # the import of the new project, then F5
    assert methods == ["time+phash", "time", "time", "time+phash"]


def alive(pid: int) -> bool:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return k32.WaitForSingleObject(handle, 0) == 0x102  # still running
    finally:
        k32.CloseHandle(handle)


def test_killing_the_window_lets_go_of_the_project(electron, project, tmp_path):
    folder = project.folder
    project.close()
    argfile, out = drive_args(tmp_path, "hold", folder)
    proc = subprocess.Popen(
        [str(electron), str(APP / "build" / "test" / "drive.js"), f"--args={argfile}"],
        env=window_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        end = time.time() + 60
        r = None
        while time.time() < end and r is None:
            if out.exists():
                try:
                    r = json.loads(out.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    pass
            time.sleep(0.05)
        assert r is not None and "error" not in r and r["view"]["state"] == "idle"
        with pytest.raises(ProjectError, match="already open"):
            Project.open(folder)
        proc.kill()  # the main process only, as a crash would end it
        t = time.time()
        while True:
            try:
                Project.open(folder).close()
                break
            except ProjectError:
                assert time.time() - t < 5, "the project stayed locked after the window died"
                time.sleep(0.02)
        while alive(r["engine_pid"]):
            assert time.time() - t < 5, "the engine outlived the window"
            time.sleep(0.02)
    finally:
        if proc.poll() is None:
            proc.kill()
