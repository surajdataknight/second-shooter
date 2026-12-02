import os
import threading

import pytest
from PIL import Image

from second_shooter import grouping, synthetic
from second_shooter.importer import ImportJob, run_import
from second_shooter.project import Project

from .conftest import tree_checksums


def files(project, status=None):
    sql = "SELECT rel_path, photo_id, status, error FROM files"
    rows = project.conn.execute(sql).fetchall()
    return {r["rel_path"]: r for r in rows if status is None or r["status"] == status}


def test_every_readable_file_once_and_failures_listed(project, shoot):
    summary = run_import(project)
    ok = files(project, "ok")
    assert set(ok) == set(shoot.truth)
    assert sorted(rel for rel, _ in summary.failures) == sorted(shoot.broken)
    assert set(files(project, "failed")) == set(shoot.broken)
    assert summary.status == "done"
    assert summary.seen == len(shoot.truth) + len(shoot.broken)


def test_originals_untouched(project, shoot):
    before = tree_checksums(shoot.root)
    run_import(project)
    run_import(project)
    assert tree_checksums(shoot.root) == before


def test_duplicate_names_and_identical_copies(project, shoot):
    run_import(project)
    ok = files(project, "ok")
    assert ok["cardA/DSC_0001.jpg"]["photo_id"] != ok["cardB/DSC_0001.jpg"]["photo_id"]
    src, dup = shoot.copies[0]
    assert ok[src]["photo_id"] == ok[dup]["photo_id"]
    photos = project.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    assert photos == len(shoot.truth) - len(shoot.copies)


def test_orientation_and_missing_time(project, shoot):
    run_import(project)
    rows = {
        r["rel_path"]: r
        for r in project.conn.execute(
            "SELECT f.rel_path, p.* FROM files f JOIN photos p USING (photo_id) WHERE f.status = 'ok'"
        )
    }
    rotated = rows["cardA/DSC_0046.jpg"]
    assert rotated["orientation"] == 6
    assert (rotated["width"], rotated["height"]) == (1200, 800)
    with Image.open(project.thumb_path(rotated["sha256"])) as thumb:
        assert thumb.size[0] > thumb.size[1]
    undated = rows["cardA/DSC_0056.jpg"]
    assert undated["capture_s"] is None and undated["dt_original"] is None
    assert rows["cardB/DSC_0001.jpg"]["subsec"] is None
    assert rows["cardA/DSC_0002.jpg"]["time_offset"] == "+05:30"


def test_cameras_are_separate_lanes(project):
    run_import(project)
    labels = sorted(r[0] for r in project.conn.execute("SELECT label FROM cameras"))
    assert labels == ["Body A #0001", "Body B #0002"]


def test_bodies_without_serial_are_split_by_folder(tmp_path):
    src = tmp_path / "photos"
    t0 = 1_800_000_000.0
    twin, solo = ("Synthetic", "Twin", None), ("Synthetic", "Solo", "S0009")
    for i in range(3):
        for folder, shade, lag in (("cardC", 60, 0.0), ("cardD", 190, 0.25)):
            im = Image.new("RGB", (96, 64), (shade, shade, shade))
            synthetic.save(im, src / folder / f"TWN_{i:04d}.jpg", twin, t0 + i * 0.5 + lag, None, True)
            synthetic.save(im, src / folder / f"SOL_{i:04d}.jpg", solo, t0 + 60 + i * 0.5 + lag, None, True)
    synthetic.save(Image.new("RGB", (96, 64)), src / "TWN_0100.jpg", twin, t0 + 300, None, True)

    project = Project.create(tmp_path / "project", src)
    try:
        run_import(project)
        labels = sorted(r[0] for r in project.conn.execute("SELECT label FROM cameras"))
        assert labels == ["Solo #0009", "Twin", "Twin (cardC)", "Twin (cardD)"]
        grouping.run_grouping(project.conn, "time")
        path_of = {r["photo_id"]: r["rel_path"] for r in files(project).values()}
        groups = sorted(sorted(path_of[p] for p in g.photo_ids) for g in grouping.effective_groups(project.conn))
        assert groups == sorted([
            [f"cardC/TWN_{i:04d}.jpg" for i in range(3)],
            [f"cardD/TWN_{i:04d}.jpg" for i in range(3)],
            sorted(f"{c}/SOL_{i:04d}.jpg" for c in ("cardC", "cardD") for i in range(3)),
            ["TWN_0100.jpg"],
        ])
    finally:
        project.close()


def test_repeat_import_is_safe(project, shoot):
    run_import(project)
    second = run_import(project)
    assert (second.new, second.changed, second.missing) == (0, 0, 0)
    assert second.unchanged == len(shoot.truth)
    assert second.failed == len(shoot.broken)
    assert project.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == second.seen


def test_cancelled_import_resumes(project, shoot):
    cancel = threading.Event()

    def on_event(kind, data):
        if kind == "photo":
            cancel.set()

    first = run_import(project, cancel=cancel, on_event=on_event, workers=1)
    assert first.status == "cancelled"
    assert 0 < len(files(project, "ok")) < len(shoot.truth)
    second = run_import(project)
    assert second.status == "done"
    assert set(files(project, "ok")) == set(shoot.truth)


def test_crashed_import_is_marked_and_resumes(project, shoot):
    def on_event(kind, data):
        if kind == "photo":
            raise RuntimeError("power cut")

    with pytest.raises(RuntimeError):
        run_import(project, on_event=on_event, workers=1)
    status = project.conn.execute("SELECT status FROM import_runs").fetchone()[0]
    assert status == "interrupted"
    assert run_import(project).status == "done"
    assert set(files(project, "ok")) == set(shoot.truth)


def test_renamed_folder_keeps_photo_ids_and_groups(project, shoot):
    run_import(project)
    grouping.run_grouping(project.conn)
    before = files(project, "ok")
    b1 = before["cardB/DSC_0003.jpg"]["photo_id"]
    grouping.split(project.conn, b1)
    groups_before = [g.photo_ids for g in grouping.effective_groups(project.conn)]

    os.rename(shoot.root / "cardB", shoot.root / "camB")
    summary = run_import(project)
    after = files(project, "ok")
    assert summary.missing == 5 and summary.new == 5
    assert after["camB/DSC_0003.jpg"]["photo_id"] == b1
    assert [g.photo_ids for g in grouping.effective_groups(project.conn)] == groups_before


def test_changed_and_deleted_files(project, shoot):
    run_import(project)
    old = files(project, "ok")
    path = shoot.root / "cardA/DSC_0035.jpg"
    with Image.open(path) as im:
        im.load()
        exif = im.getexif().tobytes()
        rotated = im.rotate(180)
    rotated.save(path, "JPEG", exif=exif)
    (shoot.root / "cardA/DSC_0056.jpg").unlink()
    summary = run_import(project)
    assert (summary.changed, summary.missing) == (1, 1)
    now = files(project)
    assert now["cardA/DSC_0035.jpg"]["photo_id"] != old["cardA/DSC_0035.jpg"]["photo_id"]
    assert now["cardA/DSC_0056.jpg"]["status"] == "missing"
    present = {f.photo_id for f in grouping.load_frames(project.conn)}
    assert old["cardA/DSC_0056.jpg"]["photo_id"] not in present


def test_background_job_reports_events(project, shoot):
    job = ImportJob(project).start()
    job.join(60)
    assert not job.running and job.error is None
    kinds = []
    while not job.events.empty():
        kinds.append(job.events.get()[0])
    assert kinds[0] == "start" and kinds[-1] == "done"
    assert kinds.count("photo") == len(shoot.truth)
    assert kinds.count("failed") == len(shoot.broken)


def test_reopen_after_import(project, shoot):
    run_import(project)
    folder = project.folder
    project.close()
    reopened = Project.open(folder)
    try:
        assert len(files(reopened, "ok")) == len(shoot.truth)
    finally:
        reopened.close()
