"""keep marks, the one undo history and the keepers csv."""

import codecs
import csv
import hashlib
import io
import os
import shutil
import threading
from datetime import datetime, timedelta

import pytest

from second_shooter import export, grouping, importer, review, synthetic
from second_shooter.engine import BUSY_EDIT, NOTHING_KEPT, NOTHING_TO_REDO, NOTHING_TO_UNDO
from second_shooter.importer import run_import
from second_shooter.project import Project

from .conftest import tree_checksums
from .test_engine import engine, error, ok, pump, sent  # noqa: F401 (fixtures)

FOLDER = "Mehndi – मेहंदी"
AT = datetime(2026, 12, 5, 14, 32, 10)


def ids_by_path(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))


def shape(conn) -> list[list[str]]:
    return [g.photo_ids for g in grouping.effective_groups(conn)]


def read_csv(data: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))


def keep_four(project, shoot):
    """cardB renamed to a non-english name; kept: a byte-copied photo, the rotated one, one in the renamed folder and
    cardA/DSC_0020."""
    if (shoot.root / "cardB").exists():
        (shoot.root / "cardB").rename(shoot.root / FOLDER)
    run_import(project)
    conn = project.conn
    grouping.run_grouping(conn)
    ids = ids_by_path(conn)
    picks = [ids["cardA/DSC_0005.jpg"], ids["cardA/DSC_0046.jpg"], ids[f"{FOLDER}/DSC_0001.jpg"],
             ids["cardA/DSC_0020.jpg"]]
    for pid in picks:
        assert review.set_kept(conn, pid, True)
    return conn, ids, picks


# keep marks and undo


def test_keeps_survive_a_renamed_folder_a_missing_file_and_reopening(project, shoot, tmp_path):
    run_import(project)
    conn = project.conn
    ids = ids_by_path(conn)
    a, b = ids["cardA/DSC_0005.jpg"], ids["cardB/DSC_0001.jpg"]
    assert review.set_kept(conn, a, True) and review.set_kept(conn, b, True)
    assert not review.set_kept(conn, a, True)  # already kept: nothing recorded
    with pytest.raises(KeyError):
        review.set_kept(conn, "0123456789ab", True)
    (shoot.root / "cardB").rename(shoot.root / "cardB-renamed")
    shutil.move(shoot.root / "cardA/DSC_0005.jpg", tmp_path / "aside.jpg")
    run_import(project)
    folder = project.folder
    project.close()
    p = Project.open(folder)
    try:
        assert review.kept(p.conn) == {a, b}
        assert ids_by_path(p.conn)["cardB-renamed/DSC_0001.jpg"] == b
        kinds = [r[0] for r in p.conn.execute("SELECT kind FROM group_edits ORDER BY edit_id")]
        assert kinds == ["keep", "keep"]
    finally:
        p.close()


def test_undo_and_redo_walk_one_history_that_survives_reopening(project):
    run_import(project)
    conn = project.conn
    grouping.run_grouping(conn)
    start = shape(conn)
    big = max(grouping.effective_groups(conn), key=lambda g: len(g.photo_ids))
    x, y = start[0][0], start[-1][0]

    grouping.split(conn, big.photo_ids[1])
    after_split = shape(conn)
    review.set_kept(conn, x, True)
    g = grouping.effective_groups(conn)
    grouping.merge(conn, [g[0].photo_ids[0], g[1].photo_ids[0]])
    after_merge = shape(conn)
    review.set_kept(conn, x, False)

    walk = []
    for _ in range(4):
        c = review.undo(conn)
        walk.append((c.kind, c.groups, shape(conn), review.kept(conn)))
    assert walk == [
        ("unkeep", False, after_merge, {x}),
        ("merge", True, after_split, {x}),
        ("keep", False, after_split, set()),
        ("split", True, start, set()),
    ]
    assert conn.execute("SELECT COUNT(*) FROM manual_groups").fetchone()[0] == 0
    assert review.undo(conn) is None

    walk = []
    for _ in range(4):
        c = review.redo(conn)
        walk.append((c.kind, shape(conn), review.kept(conn)))
    assert walk == [
        ("split", after_split, set()),
        ("keep", after_split, {x}),
        ("merge", after_merge, {x}),
        ("unkeep", after_merge, set()),
    ]
    assert review.redo(conn) is None

    # two undos, then a new edit: nothing is left to redo
    review.undo(conn)
    review.undo(conn)
    assert shape(conn) == after_split and review.kept(conn) == {x}
    review.set_kept(conn, y, True)
    assert review.redo(conn) is None

    folder = project.folder
    project.close()
    p = Project.open(folder)
    try:
        kinds = [review.undo(p.conn).kind for _ in range(3)]
        assert kinds == ["keep", "keep", "split"]
        assert shape(p.conn) == start and review.kept(p.conn) == set()
        assert review.undo(p.conn) is None
        assert review.redo(p.conn).kind == "split" and shape(p.conn) == after_split
    finally:
        p.close()


# the engine


def test_engine_keep_undo_redo_export_and_originals(engine, sent, project, shoot):
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    sheet = sent[-1]["sheet"]
    assert sheet["keeps"] == []
    pid = sheet["groups"][0]["photo_ids"][0]
    big = next(g for g in sheet["groups"] if len(g["photo_ids"]) > 2)
    assert error(engine.call("export")) == {"kind": "info", "message": NOTHING_KEPT}

    assert ok(engine.call("keep", {"photo_id": pid, "kept": True})) == {"kept": {pid: True}}
    assert ok(engine.call("sheet"))["keeps"] == [pid]
    ok(engine.call("split", {"photo_id": big["photo_ids"][1]}))

    r = ok(engine.call("undo"))
    assert r["what"] == "split" and r["sheet"]["groups"] == sheet["groups"] and r["sheet"]["keeps"] == [pid]
    r = ok(engine.call("undo"))
    assert r == {"what": "keep", "photo_ids": [pid], "kept": {pid: False}, "sheet": None}
    assert error(engine.call("undo")) == {"kind": "bell", "message": NOTHING_TO_UNDO}
    assert ok(engine.call("redo"))["what"] == "keep"
    r = ok(engine.call("redo"))
    assert r["what"] == "split" and len(r["sheet"]["groups"]) == len(sheet["groups"]) + 1
    assert error(engine.call("redo")) == {"kind": "bell", "message": NOTHING_TO_REDO}
    assert error(engine.call("keep", {"photo_id": "0123456789ab", "kept": True}))["kind"] == "bell"

    done = ok(engine.call("export"))
    assert done["rows"] == 1 and done["missing"] == []
    assert os.path.dirname(done["file"]) == str(folder / "exports")
    assert read_csv(open(done["file"], "rb").read())[0]["photo_id"] == pid

    original = ok(engine.call("original", {"photo_id": pid}))["file"]
    assert os.path.isfile(original) and original.startswith(str(shoot.root.resolve()))
    assert error(engine.call("original", {"photo_id": "0123456789ab"}))["kind"] == "none"


def test_keeps_go_on_during_an_import_but_group_undo_waits(engine, sent, project, shoot, monkeypatch):
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    groups = sent[-1]["sheet"]["groups"]
    big = next(g for g in groups if len(g["photo_ids"]) > 2)
    ok(engine.call("split", {"photo_id": big["photo_ids"][1]}))

    # a changed file is read again on the rescan, and the reading is held there
    first = importer.scan(shoot.root)[0].abs_path
    st = os.stat(first)
    os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    gate = threading.Event()
    read_entry = importer.read_entry

    def held(entry, *args):
        gate.wait(30)
        return read_entry(entry, *args)

    monkeypatch.setattr(importer, "read_entry", held)
    try:
        assert ok(engine.call("rescan")) == {"started": True}
        assert engine.importing
        pid = big["photo_ids"][0]
        assert ok(engine.call("keep", {"photo_id": pid, "kept": True})) == {"kept": {pid: True}}
        assert ok(engine.call("undo"))["what"] == "keep"
        assert error(engine.call("undo")) == {"kind": "busy", "message": BUSY_EDIT}
    finally:
        gate.set()
    pump(engine)
    assert ok(engine.call("undo"))["what"] == "split"


# the keepers csv


def test_export_matches_the_picks_exactly(project, shoot):
    (shoot.root / "cardB").rename(shoot.root / FOLDER)
    before = tree_checksums(shoot.root)
    conn, ids, picks = keep_four(project, shoot)
    done = export.export_keepers(project, now=AT)
    assert done.file == project.exports / "keepers-2026-12-05-143210.csv"
    assert done.rows == 4 and done.missing == []
    data = done.file.read_bytes()
    assert data.startswith(codecs.BOM_UTF8)
    assert data.count(b"\n") == data.count(b"\r\n") == 5
    rows = read_csv(data)
    assert list(rows[0]) == ["photo_id", "path", "status"]
    assert sorted(r["photo_id"] for r in rows) == sorted(picks)
    assert all(r["status"] == "ok" for r in rows)
    # a-z by path with case ignored: the capital M of the renamed folder comes after cardA
    assert [r["path"] for r in rows] == [
        "cardA-copy/DSC_0005.jpg", "cardA/DSC_0020.jpg", "cardA/DSC_0046.jpg", f"{FOLDER}/DSC_0001.jpg",
    ]
    assert ids[rows[0]["path"]] == ids["cardA/DSC_0005.jpg"]  # the copy's path is the sheet's
    logged = conn.execute("SELECT file, rows, missing, sha256 FROM exports").fetchall()
    assert [tuple(r) for r in logged] == [(done.file.name, 4, 0, hashlib.sha256(data).hexdigest())]
    assert tree_checksums(shoot.root) == before  # the photos were only read


def test_export_lists_a_kept_photo_whose_file_is_gone(project, shoot, tmp_path):
    conn, ids, picks = keep_four(project, shoot)
    gone = shoot.root / "cardA/DSC_0020.jpg"

    # the card was pulled out after the last scan: the database still says the file is there
    shutil.move(gone, tmp_path / "aside.jpg")
    rows = read_csv(export.export_keepers(project).file.read_bytes())
    assert len(rows) == 4
    assert [(r["path"], r["status"]) for r in rows if r["status"] != "ok"] == [("cardA/DSC_0020.jpg", "missing")]

    # a rescan marks it missing; the keep mark stays and the file still lists it at its last path
    run_import(project)
    done = export.export_keepers(project)
    rows = read_csv(done.file.read_bytes())
    assert sorted(r["photo_id"] for r in rows) == sorted(picks)
    assert done.missing == ["cardA/DSC_0020.jpg"]
    assert conn.execute("SELECT missing FROM exports ORDER BY export_id DESC").fetchone()[0] == 1

    # back in another folder: found there
    (shoot.root / "found").mkdir()
    shutil.move(tmp_path / "aside.jpg", shoot.root / "found/DSC_0020.jpg")
    run_import(project)
    rows = read_csv(export.export_keepers(project).file.read_bytes())
    assert ("found/DSC_0020.jpg", "ok") in [(r["path"], r["status"]) for r in rows]
    assert all(r["status"] == "ok" for r in rows)


def test_same_picks_give_the_same_file(project, shoot):
    conn, ids, picks = keep_four(project, shoot)
    first = export.export_keepers(project, now=AT).file.read_bytes()

    # the user splits a group, a late card brings a photo taken before the rest, camera B gets a clock fix, the
    # shoot is regrouped and the project reopened
    big = max(grouping.effective_groups(conn), key=lambda g: len(g.photo_ids))
    grouping.split(conn, big.photo_ids[1])
    im = synthetic.render(99, "face", 300, 420, 200, synthetic.random.Random(1))
    early = (synthetic.START - synthetic.EPOCH - timedelta(minutes=5)).total_seconds()
    synthetic.save(im, shoot.root / "cardC/IMG_0001.jpg", ("Synthetic", "Body C", "C0003"), early, "+05:30", True)
    run_import(project)
    cam_b = conn.execute("SELECT camera_id FROM photos WHERE photo_id = ?", (ids[f"{FOLDER}/DSC_0001.jpg"],)).fetchone()[0]
    grouping.set_clock_offset(conn, cam_b, 40.0)
    grouping.run_grouping(conn, "time")
    folder = project.folder
    project.close()
    p = Project.open(folder)
    try:
        second = export.export_keepers(p, now=AT)
        assert second.file.name == "keepers-2026-12-05-143210-2.csv"
        assert second.file.read_bytes() == first
        shas = [r[0] for r in p.conn.execute("SELECT sha256 FROM exports")]
        assert len(shas) == 2 and shas[0] == shas[1]
    finally:
        p.close()


def test_export_never_writes_over_a_file_and_makes_its_folder_again(project, shoot):
    conn, ids, picks = keep_four(project, shoot)
    shutil.rmtree(project.exports)
    a = export.export_keepers(project, now=AT).file
    assert a.parent == project.exports and a.name == "keepers-2026-12-05-143210.csv"
    mine = project.exports / "keepers-2026-12-05-143210-2.csv"
    mine.write_text("the user's own file", encoding="utf-8")
    review.set_kept(conn, picks[0], False)
    b = export.export_keepers(project, now=AT).file
    assert b.name == "keepers-2026-12-05-143210-3.csv"
    assert mine.read_text(encoding="utf-8") == "the user's own file"
    assert len(read_csv(a.read_bytes())) == 4 and len(read_csv(b.read_bytes())) == 3
    assert {p.name for p in project.exports.iterdir()} == {a.name, mine.name, b.name}  # no work file left
    for pid in picks[1:]:
        review.set_kept(conn, pid, False)
    with pytest.raises(export.NothingKept):
        export.export_keepers(project)
