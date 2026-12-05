"""the electron window, driven for real.

app/build/test/drive.js starts the window the way the app does (hidden), with the real engine as its child,
sends key and mouse input, clicks menu items, answers its dialogs and writes what the page showed to a json
file. the window must be installed (cd app; npm ci); these tests build it first, so they test the current code.
"""

import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image

from second_shooter import grouping, importer, synthetic
from second_shooter.__main__ import APP, WindowMissing, electron_path
from second_shooter.engine import NO_MODEL, default_method
from second_shooter.project import DB_NAME, Project, ProjectError

from .conftest import one_body_two_folders, save_with_preview, tree_checksums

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


def drive(electron: Path, tmp_path: Path, scenario: str, project, engine=None, switches=(), **extra) -> dict:
    argfile, out = drive_args(tmp_path, scenario, project, engine, **extra)
    proc = subprocess.run(
        [str(electron), str(APP / "build" / "test" / "drive.js"), f"--args={argfile}", *switches],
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
    # the cursor stays on the first photo the import showed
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


def menus_run(electron, shoot, tmp_path) -> tuple[dict, list[str], list[str]]:
    """the menus scenario on a new project: what the window showed, its import runs and its grouping methods."""
    folder = tmp_path / "new-project"
    r = drive(electron, tmp_path, "menus", None, folders=[str(shoot.root), str(folder)])
    p = Project.open(folder)
    try:
        runs = [x[0] for x in p.conn.execute("SELECT status FROM import_runs ORDER BY run_id")]
        methods = [x[0] for x in p.conn.execute("SELECT method FROM grouping_runs ORDER BY grouping_id")]
    finally:
        p.close()
    return r, runs, methods


def test_menu_items_and_their_keys(electron, shoot, tmp_path):
    r, runs, methods = menus_run(electron, shoot, tmp_path)
    assert r["empty"]["state"] == "none" and "Project > New" in r["empty"]["hint"]
    assert r["asked"] == [
        "Choose the folder of photos (it is only read, never changed)",
        "Choose or create an empty folder for the project (not inside the photo folder)",
        "Choose a project folder",
    ]
    expected = len(shoot.truth) - len(shoot.copies)
    assert r["created"]["title"] == "Second Shooter - photos"
    assert f"{expected} photos" in r["created"]["status"]
    # no look model in the tests: a new project groups by time alone, and the status line names the command
    assert "look model not installed: .\\.venv\\Scripts\\python -m second_shooter --get-model" in r["created"]["status"]
    assert r["radio_at_start"] == {"time": True, "phash": False, "dinov2": False}
    assert r["dinov2"]["radio"] == {"time": True, "phash": False, "dinov2": False}
    assert r["dinov2"]["status"] == r["created"]["status"]
    assert r["messages"] == [{"type": "info", "text": NO_MODEL}]
    assert r["time"]["radio"] == {"time": True, "phash": False, "dinov2": False}
    assert r["phash"]["radio"] == {"time": False, "phash": True, "dinov2": False}
    assert groups_in(r["time"]["status"]) == groups_in(r["created"]["status"])
    assert groups_in(r["time"]["status"]) < groups_in(r["phash"]["status"])  # time alone merges more
    assert r["cancelled"]["status"] == r["phash"]["status"]
    assert runs == ["done", "done"]  # the import of the new project, then F5
    assert methods == ["time", "time", "time", "time+phash"]


def test_menu_with_the_look_model_installed(electron, shoot, tmp_path, installed_model):
    r, runs, methods = menus_run(electron, shoot, tmp_path)
    assert "look model" not in r["created"]["status"]
    assert r["radio_at_start"] == {"time": False, "phash": False, "dinov2": True}
    assert r["dinov2"]["radio"] == {"time": False, "phash": False, "dinov2": True}
    assert r["messages"] == []
    # on drawn scenes the model scores retakes as alike, so it groups like time alone
    assert groups_in(r["created"]["status"]) == groups_in(r["time"]["status"]) < groups_in(r["phash"]["status"])
    assert runs == ["done", "done"]
    assert methods == ["time+dinov2", "time+dinov2", "time", "time", "time+phash"]


def test_keep_compare_undo_and_export_in_the_window(electron, project, shoot, tmp_path):
    importer.run_import(project)
    conn = project.conn
    grouping.run_grouping(conn)
    groups = grouping.effective_groups(conn)
    ids = dict(conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))
    burst = next(g for g in groups if len(g.photo_ids) >= 3).photo_ids
    rotated = ids["cardA/DSC_0046.jpg"]
    single = next(ids[rel] for rel, label in shoot.truth.items() if label == "S1")
    assert [single] in [g.photo_ids for g in groups]
    folder = project.folder
    project.close()
    before = tree_checksums(shoot.root)

    r = drive(electron, tmp_path, "review", folder, burst=burst[0], rotated=rotated, single=single)
    assert r["exit"] == 0 and r["messages"] == []
    assert r["group"] == burst
    assert r["served"] == ["error", "error", "loaded"]

    # k on the sheet
    assert r["keptOnSheet"]["tiles"] == [burst[0]]
    assert "1 kept" in r["keptOnSheet"]["view"]["status"]

    # enter: the cursor photo and the next of its group; the right side steps and comes back
    c = r["compare"]
    n = len(burst)
    assert c["opened"]["view"] == "compare"
    assert (c["opened"]["left"]["pid"], c["opened"]["right"]["pid"]) == (burst[0], burst[1])
    assert c["opened"]["left"]["loaded"] == c["opened"]["right"]["loaded"] == "yes"
    assert f"1 / {n}" in c["opened"]["left"]["cap"] and "kept" in c["opened"]["left"]["cap"]
    assert c["opened"]["left"]["kept"] and not c["opened"]["right"]["kept"]
    assert c["stepped"]["right"]["pid"] == burst[2] and f"3 / {n}" in c["stepped"]["right"]["cap"]
    assert c["back"]["right"]["pid"] == burst[1]
    assert c["opened"]["status"].startswith("Compare:")

    # z: one photo pixel per screen pixel; a drag pans both sides to the same spot, shift+drag one side
    z = r["zoom"]
    for side in ("left", "right"):
        p = z["full"][side]
        assert abs(p["w"] - p["nw"] / z["full"]["dpr"]) < 0.01 and abs(p["h"] - p["nh"] / z["full"]["dpr"]) < 0.01
        f = z["fit"][side]
        assert f["w"] <= f["W"] + 0.01 and f["h"] <= f["H"] + 0.01 and f["w"] < p["w"]
    assert abs(z["full"]["left"]["u"] - z["full"]["right"]["u"]) < 0.01
    moved = z["panned"]["left"]["u"] - z["full"]["left"]["u"]
    assert abs(moved - 120 / z["full"]["left"]["w"]) < 0.01
    assert abs(z["panned"]["left"]["u"] - z["panned"]["right"]["u"]) < 0.01
    assert abs(z["alone"]["left"]["u"] - z["panned"]["left"]["u"]) < 0.001
    assert abs((z["panned"]["right"]["u"] - z["alone"]["right"]["u"]) - 80 / z["full"]["right"]["w"]) < 0.01
    # a click zooms with the clicked spot staying under the mouse
    f, k = z["fit"]["right"], z["clicked"]["right"]
    x = f["W"] / 2 + 50
    assert abs(k["w"] - k["nw"] / z["fit"]["dpr"]) < 0.01
    assert abs((x - f["left"]) / f["w"] - (x - k["left"]) / k["w"]) < 0.01

    # 2 keeps the right photo, 1 unkeeps the left, up makes the right photo the favourite, esc goes back
    k = r["keys"]
    assert k["keptRight"]["right"]["kept"] and k["keptRight"]["left"]["kept"]
    assert not k["unkeptLeft"]["left"]["kept"]
    assert (k["promoted"]["left"]["pid"], k["promoted"]["right"]["pid"]) == (burst[1], burst[2])
    assert "favourite" in k["promoted"]["left"]["cap"] and "kept" in k["promoted"]["left"]["cap"]
    assert k["view"] == "sheet" and k["back"]["cursor"] == burst[1]
    assert r["keptAfterCompare"] == [burst[1]]

    # ctrl+z / ctrl+y: the keep marks, then a split
    h = r["history"]
    assert sorted(h["undoKeep"]["tiles"]) == sorted([burst[0], burst[1]])
    assert h["undoKeep"]["view"]["status"] == "Undone: unkeep"
    assert h["redoKeep"]["tiles"] == [burst[1]] and h["redoKeep"]["view"]["status"] == "Redone: unkeep"
    g = h["before"]["groups"]
    assert [h[k]["groups"] for k in ("split", "undoSplit", "redoSplit", "undoAgain")] == [g + 1, g, g + 1, g]
    assert h["undoSplit"]["status"] == "Undone: split" and h["undoSplit"]["cursor"] == burst[1]
    assert h["redoSplit"]["status"] == "Redone: split"
    assert h["undoAgain"]["status"] == "Undone: split"

    # the rotated photo the right way up; a photo alone in its group opens alone
    v = r["views"]
    assert v["rotated"]["left"]["pid"] == rotated
    assert (v["rotated"]["left"]["nw"], v["rotated"]["left"]["nh"]) == (1200, 800)
    with Image.open(shoot.root / "cardA/DSC_0046.jpg") as im:
        assert im.size == (800, 1200)  # stored on its side
    assert v["single"]["left"]["pid"] == single and v["single"]["right"]["hidden"]
    assert v["singleBeeps"] == 1

    # ctrl+e: the csv, a message with show in folder, and the file picked in its folder
    e = r["exported"]
    assert len(e["choices"]) == 1 and e["choices"][0]["buttons"] == ["Show in folder", "OK"]
    assert e["choices"][0]["type"] == "info" and e["choices"][0]["text"].startswith("1 kept photo written to keepers-")
    (shown,) = e["shown"]
    assert os.path.dirname(shown) == str(folder / "exports")
    rows = list(csv.DictReader(open(shown, encoding="utf-8-sig", newline="")))
    assert [(row["photo_id"], row["status"]) for row in rows] == [(burst[1], "ok")]

    p = Project.open(folder)
    try:
        conn = p.conn
        assert [x[0] for x in conn.execute("SELECT photo_id FROM keeps")] == [burst[1]]
        kinds = [x[0] for x in conn.execute("SELECT kind FROM group_edits ORDER BY edit_id")]
        assert kinds == ["keep", "keep", "unkeep", "undo", "unkeep", "split", "undo", "split", "undo"]
        assert conn.execute("SELECT COUNT(*) FROM manual_groups").fetchone()[0] == 0
        assert [tuple(x) for x in conn.execute("SELECT file, rows, missing FROM exports")] == [
            (os.path.basename(shown), 1, 0)
        ]
    finally:
        p.close()
    assert tree_checksums(shoot.root) == before  # the originals were only read
    assert not any("Uncaught" in line for line in r["console"])


def test_compare_view_shows_the_picture_not_the_built_in_preview(electron, tmp_path):
    src = tmp_path / "photos"
    save_with_preview(synthetic.background(1), src / "DSC00001.JPG", ("Sony", "ILCE-TEST", "1234567"), 1.8e9, 6)
    p = Project.create(tmp_path / "project", src)
    try:
        assert importer.run_import(p).failures == []
        grouping.run_grouping(p.conn)
        (pid,) = [r[0] for r in p.conn.execute("SELECT photo_id FROM files")]
    finally:
        p.close()

    r = drive(electron, tmp_path, "compare_one", tmp_path / "project", photo=pid)
    assert r["exit"] == 0 and r["messages"] == []
    left = r["view"]["left"]
    assert (left["pid"], left["loaded"]) == (pid, "yes")
    # the 1200 x 800 picture the right way up, not the 480 x 320 preview
    assert (left["nw"], left["nh"]) == (800, 1200)
    assert not any("Uncaught" in line for line in r["console"])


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


# what the window may do on the network while it runs, none of it carrying data: chromium asks windows for proxy
# settings, and when "automatically detect settings" is on it looks up the local name wpad; it learns whether ipv6
# works by asking windows for a route to a public address (a udp connect sends nothing)
LOOKUPS_ALLOWED = {"wpad:80"}
ROUTE_CHECKS = {"[2001:4860:4860::8888]:443"}
# python audit events that reach for the network; the engine must raise none of them
NET_EVENTS = ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
              "socket.gethostbyaddr", "socket.bind", "urllib.Request", "http.client.connect")


def watched_engine(log: Path) -> list[str]:
    """the engine as the window starts it, with an audit hook writing every network event it raises to log."""
    code = "\n".join([
        "import runpy, sys",
        f"log = open({str(log)!r}, 'a', encoding='utf-8')",
        "def hook(event, args):",
        f"    if event.startswith({NET_EVENTS!r}):",
        "        log.write(f'{event} {args!r:.300}\\n')",
        "        log.flush()",
        "sys.addaudithook(hook)",
        "sys.argv = [sys.argv[0]]",
        "runpy.run_module('second_shooter.engine', run_name='__main__', alter_sys=True)",
    ])
    return [sys.executable, "-u", "-c", code]


def outside_contacts(netlog: Path) -> list[str]:
    """every request, name lookup and connection in chromium's net log that is not one of the harmless ones above."""
    log = json.loads(netlog.read_text(encoding="utf-8"))  # whole: the window quit normally
    kinds = {v: k for k, v in log["constants"]["logEventTypes"].items()}
    sources = {v: k for k, v in log["constants"]["logSourceType"].items()}
    found = []
    for ev in log["events"]:
        p = ev.get("params") or {}
        kind, source = kinds[ev["type"]], sources[ev["source"]["type"]]
        if kind.endswith("LOCAL_ADDRESS"):
            continue  # this pc's own address
        if "url" in p:
            found.append(f"{kind} {p['url']}")
        if "host" in p and p["host"] not in LOOKUPS_ALLOWED:
            found.append(f"{kind} {p['host']}")
        if "address" in p and not (source.startswith("UDP") and p["address"] in ROUTE_CHECKS):
            found.append(f"{kind} {source} {p['address']}")
        if "address_list" in p:
            found.append(f"{kind} {p['address_list']}")
    return found


def groups_of(scan: dict) -> list[list[str]]:
    """the sheet's groups, top to bottom, from what the window drew."""
    by: dict[int, list[str]] = {}
    for p in scan["order"]:
        by.setdefault(scan["groupOf"][p], []).append(p)
    return list(by.values())


@pytest.mark.parametrize("look", ["time", "dinov2"])
def test_demo_from_import_to_export(electron, shoot, tmp_path, request, look):
    """the demo shoot (two similar walks, a singleton, a rotated photo, duplicate names, a copy, broken files)
    imported in the window, two groups put right, keepers marked, the window closed and opened again, then exported.
    without the look model new projects group by time; with it, by time and look."""
    if look == "dinov2":
        request.getfixturevalue("installed_model")
    ids = {rel: photo_id_of(shoot.root / rel) for rel in shoot.truth}
    label = {ids[rel]: name for rel, name in shoot.truth.items()}
    paths_of: dict[str, set[str]] = {}
    for rel, pid in ids.items():
        paths_of.setdefault(pid, set()).add(rel)
    readable = set(ids.values())
    assert len(readable) == len(shoot.truth) - len(shoot.copies)
    walk1 = [ids[rel] for rel in sorted(shoot.truth) if shoot.truth[rel] == "W1" and not rel.startswith("cardA-copy/")]
    walk2 = [ids[rel] for rel in sorted(shoot.truth) if shoot.truth[rel] == "W2"]

    # the same import in python first, to know which groups the window will get wrong
    plan = Project.create(tmp_path / "plan", shoot.root)
    try:
        importer.run_import(plan)
        grouping.run_grouping(plan.conn, default_method())  # what the window uses for a new project
        auto = [g.photo_ids for g in grouping.effective_groups(plan.conn)]
    finally:
        plan.close()
    walk1_groups = [g for g in auto if set(g) & set(walk1)]
    assert len(walk1_groups) == 2, "the first walk is no longer cut by the span limit"
    assert set(walk1_groups[1]) & set(walk2), "the second walk no longer joins the end of the first"

    folder = tmp_path / "project"
    Project.create(folder, shoot.root).close()
    before = tree_checksums(shoot.root)
    # on the sheet: the rotated photo, a name both cards use, a photo copied to a second folder
    keep = [ids["cardA/DSC_0046.jpg"], ids["cardB/DSC_0001.jpg"], ids["cardA/DSC_0005.jpg"]]
    picks = sorted({walk2[0], walk2[1], *keep})

    sittings = {}
    for scenario, extra in (
        ("demo_edit", {"split": walk2[0], "merge": walk1_groups[1][0], "pair": walk2[0], "keep": keep}),
        ("demo_check", {}),
    ):
        netlog = tmp_path / f"{scenario}.netlog.json"
        engine_log = tmp_path / f"{scenario}.engine-net.txt"
        r = drive(electron, tmp_path, scenario, folder, engine=watched_engine(engine_log),
                  switches=[f"--log-net-log={netlog}"], **extra)
        assert r["exit"] == 0 and r["messages"] == []
        assert not any("Uncaught" in line for line in r["console"])
        # offline: no request or connection from the window, no network call from the engine
        assert outside_contacts(netlog) == []
        assert not engine_log.exists() or engine_log.read_text(encoding="utf-8") == ""
        Project.open(folder).close()  # the window let go of the project when it closed
        sittings[scenario] = r
    edit, check = sittings["demo_edit"], sittings["demo_check"]

    # every readable file shows once; the broken ones are listed, in both sittings
    for r in (edit, check):
        order = r["scan"]["order"]
        assert len(order) == len(set(order)) and set(order) == readable
        assert f"{len(readable)} photos" in r["first"]["status"]
        assert f"{len(shoot.broken)} could not be read" in r["first"]["status"]
        lines = r["failed"].splitlines()
        assert len(lines) == len(shoot.broken) and all(any(b in line for line in lines) for b in shoot.broken)
    assert groups_of(edit["scan"]) == auto  # the window grouped like the plan

    # the two walks put right: the first in one group, the second in its own
    edited = groups_of(edit["edited"])
    assert walk1 in edited and walk2 in edited
    assert len(edited) == len(auto)  # one split, one merge
    # a pair kept by comparing: the second walk's first two frames side by side
    assert (edit["pair"]["left"]["pid"], edit["pair"]["right"]["pid"]) == (walk2[0], walk2[1])
    assert edit["pairKept"]["left"]["kept"] and edit["pairKept"]["right"]["kept"]
    assert sorted(edit["edited"]["kept"]) == picks

    # opened again: the same groups, the same keep marks
    assert groups_of(check["scan"]) == edited
    assert check["scan"]["headers"] == edit["edited"]["headers"]
    assert sorted(check["scan"]["kept"]) == picks

    # the csv holds exactly the picks, each at a path where that picture is; the duplicate name keeps its folder
    (shown,) = check["exported"]["shown"]
    assert os.path.dirname(shown) == str(folder / "exports")
    rows = list(csv.DictReader(open(shown, encoding="utf-8-sig", newline="")))
    assert sorted(row["photo_id"] for row in rows) == picks and len(rows) == len(picks)
    assert all(row["status"] == "ok" and row["path"] in paths_of[row["photo_id"]] for row in rows)
    assert {row["path"] for row in rows} >= {"cardB/DSC_0001.jpg", "cardA/DSC_0046.jpg"}
    assert check["exported"]["choices"][0]["text"].startswith(f"{len(picks)} kept photos written to keepers-")
    assert {label[p] for p in picks} == {"W1", "W2", "R1", "B1"}

    assert tree_checksums(shoot.root) == before  # the originals were only read


def demo_window_pid(folder: Path) -> int | None:
    """the main electron process the demo command started for this project, if it is running."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name = 'electron.exe'\" | "
          "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout
    for line in out.splitlines():
        pid, _, cmd = line.partition("\t")
        if f"--project={folder}" in cmd and "--type=" not in cmd:
            return int(pid)
    return None


def import_done(folder: Path) -> bool:
    """read-only, so it never takes the project's lock while the window opens it."""
    db = folder / DB_NAME
    if not db.exists():
        return False
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1)) as c:
            return c.execute("SELECT COUNT(*) FROM import_runs WHERE status = 'done'").fetchone()[0] > 0
    except sqlite3.Error:
        return False


def test_the_demo_command_opens_the_window_and_closes_cleanly(electron, tmp_path):
    """the command the user types, run for real: the window shows (for a few seconds), imports, and closes."""
    demo = tmp_path / "demo"
    folder = (demo / "project").resolve()
    err = open(tmp_path / "stderr.txt", "w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([sys.executable, "-m", "second_shooter", "--demo", str(demo)], cwd=APP.parent,
                            env=window_env(), stdout=subprocess.DEVNULL, stderr=err)
    try:
        end = time.time() + 90
        while not import_done(folder):
            assert proc.poll() is None, f"the demo command ended early (exit {proc.returncode})"
            assert time.time() < end, "the window did not finish importing the demo"
            time.sleep(0.2)
        with pytest.raises(ProjectError, match="already open"):
            Project.open(folder)
        pid = demo_window_pid(folder)
        assert pid is not None
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)  # no /f: the window is asked to close
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            proc.wait(timeout=30)
        err.close()
    Project.open(folder).close()
    assert (demo / "photos" / "cardA" / "DSC_0001.jpg").is_file()
