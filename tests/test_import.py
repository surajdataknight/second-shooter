import os
import shutil
import sqlite3
import threading

import pytest
from PIL import Image

from second_shooter import grouping, importer, synthetic
from second_shooter.importer import ImportJob, camera_folder, run_import
from second_shooter.project import Project

from .conftest import save_with_preview, tree_checksums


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


@pytest.mark.parametrize("orientation", [1, 6])
def test_jpeg_with_a_built_in_preview_is_read_from_its_picture(tmp_path, orientation):
    src = tmp_path / "photos"
    picture = synthetic.background(1)
    camera, when = ("Sony", "ILCE-TEST", "1234567"), 1_800_000_000.25
    synthetic.save(picture, src / "plain.jpg", camera, when, "+05:30", True, orientation)
    preview = save_with_preview(picture, src / "DSC00001.JPG", camera, when, orientation)
    synthetic.save(preview, src / "preview.jpg", camera, when, "+05:30", True, orientation)
    with Image.open(src / "DSC00001.JPG") as im:
        assert (im.format, im.n_frames) == ("MPO", 2)

    p = Project.create(tmp_path / "project", src)
    try:
        summary = run_import(p)
        assert summary.failures == []
        rows = {
            r["rel_path"]: r
            for r in p.conn.execute("SELECT f.rel_path, p.* FROM files f JOIN photos p USING (photo_id)")
        }
        mpo, plain = rows["DSC00001.JPG"], rows["plain.jpg"]
        same = ("camera_id", "width", "height", "orientation", "dt_original", "subsec", "time_offset", "capture_s", "phash")
        assert [mpo[c] for c in same] == [plain[c] for c in same]
        assert (mpo["width"], mpo["height"]) == ((1200, 800) if orientation == 1 else (800, 1200))
        assert mpo["phash"] != rows["preview.jpg"]["phash"]
        with Image.open(p.thumb_path(mpo["sha256"])) as a, Image.open(p.thumb_path(plain["sha256"])) as b:
            assert a.size == b.size and a.tobytes() == b.tobytes()
    finally:
        p.close()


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


@pytest.mark.parametrize(
    "rel_path, source, folder",
    [
        ("cardA/x.jpg", "shoot", "cardA"),
        ("cam1/DCIM/100CANON/x.jpg", "shoot", "cam1"),
        ("cam1/DCIM/101CANON/x.jpg", "shoot", "cam1"),
        ("100CANON/x.jpg", "DCIM", ""),
        ("101canon/x.jpg", "dcim", ""),
        ("JPG/cam1/x.jpg", "shoot", "JPG/cam1"),
        ("day1/cam2/x.jpg", "shoot", "day1/cam2"),
        ("phone/DCIM/Camera/x.jpg", "shoot", "phone/Camera"),
        ("100CANON/x.jpg", "shoot", "100CANON"),
        ("2024_WED/x.jpg", "shoot", "2024_WED"),
        ("DCIM/cam1/x.jpg", "shoot", "cam1"),
        ("x.jpg", "shoot", ""),
    ],
)
def test_camera_folder_skips_only_what_the_camera_made(rel_path, source, folder):
    assert camera_folder(rel_path, source) == folder


def test_burst_across_a_new_camera_folder_stays_one_camera(tmp_path):
    src = tmp_path / "DCIM"
    t0 = 1_800_000_000.0
    twin = ("Synthetic", "Twin", None)
    for i, (folder, num) in enumerate([("100CANON", 998), ("100CANON", 999), ("101CANON", 1000), ("101CANON", 1001)]):
        im = Image.new("RGB", (96, 64), (100, 100, 100))
        synthetic.save(im, src / folder / f"IMG_{num:04d}.jpg", twin, t0 + i * 0.5, None, True)

    project = Project.create(tmp_path / "project", src)
    try:
        run_import(project)
        assert [r[0] for r in project.conn.execute("SELECT label FROM cameras")] == ["Twin"]
        grouping.run_grouping(project.conn, "time")
        assert [len(g.photo_ids) for g in grouping.effective_groups(project.conn)] == [4]
    finally:
        project.close()


def test_repeat_import_is_safe(project, shoot):
    run_import(project)
    second = run_import(project)
    assert (second.new, second.changed, second.missing) == (0, 0, 0)
    assert second.unchanged == len(shoot.truth)
    assert second.failed == len(shoot.broken)
    assert project.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == second.seen


@pytest.mark.parametrize("deleted", ["cache/thumbs", "cache"])
def test_deleted_thumbnail_folder_is_rebuilt(project, shoot, deleted):
    run_import(project)
    ids = {rel: r["photo_id"] for rel, r in files(project, "ok").items()}
    shutil.rmtree(project.folder / deleted)
    summary = run_import(project)
    assert summary.failed == len(shoot.broken)
    assert {rel: r["photo_id"] for rel, r in files(project, "ok").items()} == ids
    assert all(project.thumb_path(sha).exists() for (sha,) in project.conn.execute("SELECT sha256 FROM photos"))


def test_thumbnail_write_failure_is_not_a_decode_failure(project, shoot):
    shutil.rmtree(project.folder / "cache")
    (project.folder / "cache").write_text("not a folder")
    summary = run_import(project)
    assert summary.failed == summary.seen
    errors = dict(summary.failures)
    assert all(errors[rel].startswith("cannot save thumbnail") for rel in shoot.truth)
    assert all(errors[rel].startswith("cannot decode") for rel in shoot.broken)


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


def test_first_files_are_committed_one_at_a_time(project, shoot, monkeypatch):
    monkeypatch.setattr(importer, "COMMIT_FIRST_ONE_BY_ONE", 3)
    monkeypatch.setattr(importer, "COMMIT_EVERY_S", 3600)
    monkeypatch.setattr(importer, "COMMIT_EVERY_N", 1000)
    reader = sqlite3.connect(project.db_path)
    done, visible = [], []

    def on_event(kind, data):
        if kind == "progress":
            done.append(data["done"])
        elif kind == "photo":
            # the window reads each announced photo on its own connection
            row = reader.execute("SELECT 1 FROM photos WHERE photo_id = ?", (data["photo_id"],)).fetchone()
            visible.append(row is not None)

    try:
        summary = run_import(project, on_event=on_event)
    finally:
        reader.close()
    assert done == [0, 1, 2, 3, summary.seen]
    assert visible and all(visible)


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
