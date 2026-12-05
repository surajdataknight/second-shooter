import json
import subprocess
import sys
import threading
import time

import pytest

from second_shooter import grouping, importer
from second_shooter.engine import BAD_SECONDS, BUSY_CAMERAS, BUSY_EDIT, BUSY_REGROUP, Engine
from second_shooter.project import Project

from .conftest import one_body_two_folders


@pytest.fixture
def sent():
    return []


@pytest.fixture
def engine(sent):
    e = Engine(sent.append)
    yield e
    e.shutdown()


def pump(e: Engine, seconds: float = 60) -> None:
    end = time.time() + seconds
    while e.importing:
        assert time.time() < end, "import did not finish"
        e.step(timeout=seconds)
    e.flush()


def ok(reply: dict):
    assert "error" not in reply, reply
    return reply["result"]


def error(reply: dict) -> dict:
    assert "error" in reply, reply
    return reply["error"]


def test_open_imports_and_sends_photos_then_the_sheet(engine, sent, project, shoot):
    folder = project.folder
    project.close()
    opened = ok(engine.call("open", {"folder": str(folder)}))
    assert opened["importing"] and not opened["project"]["source_missing"]
    assert opened["project"]["thumbs"] == str(folder / "cache" / "thumbs")
    pump(engine)
    kinds = [(m["event"], m.get("kind")) for m in sent]
    assert kinds[0] == ("import", "start") and kinds[-1] == ("import_done", None)
    announced = [p["photo_id"] for m in sent if m["event"] == "photos" for p in m["photos"]]
    expected = len(shoot.truth) - len(shoot.copies)
    assert len(announced) == len(set(announced)) == expected
    assert sum(m["count"] for m in sent if m.get("kind") == "failed") == len(shoot.broken)
    sheet = sent[-1]["sheet"]
    assert sent[-1]["failed"] == len(shoot.broken)
    assert {p["photo_id"] for p in sheet["photos"]} == set(announced)
    assert sorted(pid for g in sheet["groups"] for pid in g["photo_ids"]) == sorted(announced)
    assert sheet["close_calls"] and sheet["method"] == "time" and sheet["look_model"] is False
    copies = {p["path"]: p["copies"] for p in sheet["photos"]}
    assert max(copies.values()) == 2


def test_engine_loads_the_hash_library_at_start(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(importer, "warm_up", called.set)
    e = Engine(lambda msg: None)
    assert called.wait(5)
    e.shutdown()


def test_refuses_a_project_open_elsewhere(engine, project):
    err = error(engine.call("open", {"folder": str(project.folder)}))
    assert err == {
        "kind": "project", "message": "this project is already open in another window", "has_project": False,
    }


def test_edits_wait_for_the_import(engine, sent, project, shoot, monkeypatch):
    gate = threading.Event()
    read_entry = importer.read_entry
    first = importer.scan(shoot.root)[0].rel_path

    def held(entry, *args):
        if entry.rel_path != first:
            gate.wait(30)
        return read_entry(entry, *args)

    monkeypatch.setattr(importer, "read_entry", held)
    folder = project.folder
    project.close()
    try:
        ok(engine.call("open", {"folder": str(folder)}))
        while not any(m["event"] == "photos" for m in sent):
            engine.step(timeout=20)
        engine.flush()
        pid = next(m for m in sent if m["event"] == "photos")["photos"][0]["photo_id"]
        assert error(engine.call("split", {"photo_id": pid})) == {"kind": "busy", "message": BUSY_EDIT}
        assert error(engine.call("merge", {"photo_ids": [pid, pid]})) == {"kind": "busy", "message": BUSY_EDIT}
        # the method is kept even though the regroup must wait; the end of the import groups with it
        assert error(engine.call("regroup", {"method": "time"})) == {"kind": "busy", "message": BUSY_REGROUP}
        assert engine.method == "time"
        assert error(engine.call("apply_cameras", {"joins": {}, "clocks": {}})) == {"kind": "info", "message": BUSY_CAMERAS}
    finally:
        gate.set()
    pump(engine)
    conn = engine.project.conn
    assert conn.execute("SELECT method FROM grouping_runs WHERE active = 1").fetchone()[0] == "time"
    assert conn.execute("SELECT COUNT(*) FROM manual_groups").fetchone()[0] == 0


def test_stop_ends_the_import_as_cancelled(engine, sent, project, shoot, monkeypatch):
    gate = threading.Event()
    read_entry = importer.read_entry
    first = importer.scan(shoot.root)[0].rel_path

    def held(entry, *args):
        if entry.rel_path != first:
            gate.wait(30)
        return read_entry(entry, *args)

    monkeypatch.setattr(importer, "read_entry", held)
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    while not any(m["event"] == "photos" for m in sent):
        engine.step(timeout=20)
    assert ok(engine.call("stop")) == {}
    gate.set()
    pump(engine)
    assert sent[-1]["event"] == "import_done"
    status = engine.project.conn.execute("SELECT status FROM import_runs").fetchone()[0]
    assert status == "cancelled"
    assert ok(engine.call("rescan")) == {"started": True}
    assert ok(engine.call("rescan")) == {"started": False}
    pump(engine)


def test_split_merge_and_regroup(engine, sent, project, shoot):
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    groups = sent[-1]["sheet"]["groups"]
    big = next(g for g in groups if len(g["photo_ids"]) > 2)
    assert error(engine.call("split", {"photo_id": big["photo_ids"][0]}))["kind"] == "bell"
    sheet = ok(engine.call("split", {"photo_id": big["photo_ids"][1]}))
    assert len(sheet["groups"]) == len(groups) + 1
    assert sum(g["manual"] for g in sheet["groups"]) == 2
    sheet = ok(engine.call("merge", {"photo_ids": [big["photo_ids"][1], big["photo_ids"][0]]}))
    assert len(sheet["groups"]) == len(groups)
    assert error(engine.call("merge", {"photo_ids": big["photo_ids"][:2]}))["kind"] == "bell"
    runs = engine.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0]
    sheet = ok(engine.call("regroup", {"method": "time"}))
    assert sheet["method"] == "time"
    assert engine.project.conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0] == runs + 1


def test_reopening_the_open_project_works_and_drops_old_import_events(engine, sent, project, shoot):
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    engine.step(timeout=20)  # the import is under way
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    assert sum(m["event"] == "import_done" for m in sent) == 1
    runs = engine.project.conn.execute("SELECT status FROM import_runs ORDER BY run_id").fetchall()
    assert [r[0] for r in runs][-1] == "done"


def test_cameras_dialog_data_and_apply(engine, tmp_path):
    src = tmp_path / "photos"
    one_body_two_folders(src)
    Project.create(tmp_path / "project", src).close()
    ok(engine.call("open", {"folder": str(tmp_path / "project")}))
    pump(engine)
    cams = ok(engine.call("cameras"))
    assert [(c["name"], c["photos"], c["clock"], c["joined_to"]) for c in cams] == [
        ("Twin (cam1/ceremony)", 3, "0", None), ("Twin (cam1/portraits)", 3, "0", None),
    ]
    assert error(engine.call("apply_cameras", {"joins": {"1": None, "2": None}, "clocks": {"1": "abc", "2": "0"}})) == {
        "kind": "error", "message": BAD_SECONDS,
    }
    loop = error(engine.call("apply_cameras", {"joins": {"1": 2, "2": 1}, "clocks": {"1": "0", "2": "0"}}))
    assert loop["kind"] == "error" and "same camera as the other" in loop["message"]
    sheet = ok(engine.call("apply_cameras", {"joins": {"1": None, "2": 1}, "clocks": {"1": "-90", "2": "0"}}))
    assert [len(g["photo_ids"]) for g in sheet["groups"]] == [6]
    conn = engine.project.conn
    assert grouping.camera_lanes(conn) == {1: 1, 2: 1}
    assert conn.execute("SELECT clock_offset_s FROM cameras WHERE camera_id = 1").fetchone()[0] == -90


def test_over_a_real_pipe_and_quits_when_its_stdin_closes(project, shoot):
    # an import over real pipes once hung: a thread waiting on the stdin pipe held up scipy's loading
    folder = project.folder
    project.close()
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "second_shooter.engine"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    errors = []
    threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True).start()
    proc.stdin.write(json.dumps({"id": 7, "cmd": "open", "args": {"folder": str(folder)}}).encode() + b"\n")
    proc.stdin.flush()
    seen = []

    def read():
        for line in proc.stdout:
            seen.append(json.loads(line))
            if seen[-1].get("event") == "import_done":
                return

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(60)
    try:
        assert seen and seen[0]["id"] == 7 and seen[0]["result"]["importing"]
        assert seen[-1].get("event") == "import_done", b"".join(errors).decode(errors="replace")[-2000:]
        with pytest.raises(Exception):
            Project.open(folder)  # held by the engine
        proc.stdin.close()
        assert proc.wait(15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    Project.open(folder).close()


def test_bad_lines_and_unknown_requests(engine, sent):
    engine.inbox.put(("request", b"not json"))
    engine.step(timeout=1)
    assert sent == []
    assert error(engine.call("nope")) == {"kind": "bug", "message": "unknown request 'nope'"}
    assert error(engine.call("sheet")) == {"kind": "none", "message": "no project is open"}
    assert ok(engine.call("regroup", {"method": "time"})) is None
    assert engine.method == "time"
