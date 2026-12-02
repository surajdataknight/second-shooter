import json

import pytest
from PIL import Image

from second_shooter import grouping, synthetic
from second_shooter.grouping import Frame, Settings, group_frames, uncertain
from second_shooter.importer import run_import
from second_shooter.project import Project
from second_shooter.synthetic import CAMERA_B_CORRECTION_S

from .conftest import one_body_two_folders

BASE = 0x0F0F0F0F0F0F0F0F


def frame(pid, t, phash=BASE, camera=1, seq=None):
    return Frame(pid, camera, t, seq, phash, pid)


def flip(n_bits):
    return BASE ^ ((1 << n_bits) - 1)


def groups_of(members):
    out = {}
    for m in members:
        out.setdefault(m.group_no, []).append(m.photo_id)
    return list(out.values())


def test_gap_breaks_a_group():
    ms = group_frames([frame("a", 0), frame("b", 2.0), frame("c", 4.01)], "time")
    assert groups_of(ms) == [["a", "b"], ["c"]]
    assert ms[2].reason == "gap"


def test_span_caps_a_long_burst():
    frames = [frame(str(i), i * 1.0) for i in range(8)]
    ms = group_frames(frames, "time")
    assert groups_of(ms) == [["0", "1", "2", "3", "4", "5", "6"], ["7"]]
    assert ms[7].reason == "span"


def test_hash_checks_previous_and_first_frame():
    frames = [frame("a", 0, BASE), frame("b", 0.5, flip(6)), frame("c", 1.0, flip(12))]
    time_only = group_frames(frames, "time")
    with_hash = group_frames(frames, "time+phash")
    assert groups_of(time_only) == [["a", "b", "c"]]
    assert groups_of(with_hash) == [["a", "b"], ["c"]]
    assert with_hash[2].reason == "bits_first"
    assert (with_hash[2].bits_prev, with_hash[2].bits_first) == (6, 12)


def test_cameras_and_undated_frames_stay_apart():
    frames = [
        frame("a1", 0), frame("b1", 0.5, camera=2), frame("a2", 1.0),
        frame("u", None), frame("b2", 1.0, camera=2),
    ]
    ms = group_frames(frames, "time")
    assert groups_of(ms) == [["a1", "a2"], ["u"], ["b1", "b2"]]
    assert next(m for m in ms if m.photo_id == "u").reason == "no_time"


def test_same_second_frames_ordered_by_sequence_number():
    frames = [frame("x", 10.0, seq=12), frame("y", 10.0, seq=11), frame("z", 11.0, seq=13)]
    assert [m.photo_id for m in group_frames(frames, "time")] == ["y", "x", "z"]


def test_close_calls_are_flagged():
    s = Settings()
    frames = [frame("a", 0), frame("b", 1.8), frame("c", 3.0, flip(9)), frame("d", 20.0)]
    ms = group_frames(frames, "time+phash", s)
    flagged = {(a, b) for a, b, _ in uncertain(ms, "time+phash", s)}
    assert flagged == {("a", "b"), ("b", "c")}


def test_unknown_method():
    with pytest.raises(ValueError):
        group_frames([], "faces")


def test_undated_frames_sit_by_file_number():
    def f(pid, t, seq, path, lane=1):
        return Frame(pid, lane, t, seq, BASE, path)

    frames = [
        f("a5", 0.0, 5, "card1/DSC_0005.jpg"), f("a7", 1.0, 7, "card1/DSC_0007.jpg"),
        f("u6", None, 6, "card1/DSC_0006.jpg"),  # after the nearest lower number
        f("u3", None, 3, "card1/DSC_0003.jpg"),  # no lower number: before the nearest higher
        f("b2", 100.0, 2, "card2/DSC_0002.jpg"),
        f("v5", None, 5, "card2/DSC_0005.jpg"),  # numbering restarted on card 2: its own card wins
        f("w6", None, 6, "edits/DSC_0006.jpg"),  # no dated photo in its folder: the camera's other folders
        f("x6", None, 6, "card1/DSC_0006.jpg", lane=2),  # a camera with no dated photo
        f("n", None, None, "card1/final.jpg"),  # no file number
    ]
    assert grouping.anchors(frames) == {"u6": ("a5", 1), "u3": ("a5", -1), "v5": ("b2", 1), "w6": ("a5", 1)}


# with the database


def ids_by_path(project):
    return dict(project.conn.execute("SELECT rel_path, photo_id FROM files WHERE status = 'ok'"))


def test_run_is_stored_with_its_settings(project):
    run_import(project)
    gid = grouping.run_grouping(project.conn, "time", Settings(3.0, 6.0, 10))
    run = project.conn.execute("SELECT * FROM grouping_runs WHERE grouping_id = ?", (gid,)).fetchone()
    assert run["method"] == "time" and '"gap_s": 3.0' in run["settings"]
    assert run["hash_version"].startswith("phash64/")
    assert grouping.active_grouping(project.conn) == gid
    stored = grouping.stored_members(project.conn, gid)
    assert len(stored) == project.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]


def test_split_and_merge_survive_regrouping(project):
    run_import(project)
    conn = project.conn
    grouping.run_grouping(conn, "time")
    ids = ids_by_path(project)
    q2_start = ids["cardA/DSC_0052.jpg"]
    q1_first = ids["cardA/DSC_0048.jpg"]
    g = next(g for g in grouping.effective_groups(conn) if q2_start in g.photo_ids)
    assert q1_first in g.photo_ids  # the quick retakes are merged by time alone

    grouping.split(conn, q2_start)
    walk_a, walk_b = ids["cardA/DSC_0040.jpg"], ids["cardA/DSC_0039.jpg"]
    grouping.merge(conn, [walk_a, walk_b])
    edited = [g.photo_ids for g in grouping.effective_groups(conn)]

    grouping.run_grouping(conn, "time+phash", Settings(1.0, 6.0, 6))
    regrouped = [g.photo_ids for g in grouping.effective_groups(conn)]
    for photo_ids in edited:
        if q2_start in photo_ids or walk_a in photo_ids:
            assert photo_ids in regrouped
    edits = conn.execute("SELECT kind FROM group_edits ORDER BY edit_id").fetchall()
    assert [e[0] for e in edits] == ["split", "merge"]


def test_split_needs_a_later_frame(project):
    run_import(project)
    grouping.run_grouping(project.conn)
    first = grouping.effective_groups(project.conn)[0].photo_ids[0]
    with pytest.raises(ValueError):
        grouping.split(project.conn, first)


def test_clock_correction_moves_camera_b_without_regrouping(project):
    run_import(project)
    conn = project.conn
    grouping.run_grouping(conn)
    ids = ids_by_path(project)
    before = sorted(sorted(g.photo_ids) for g in grouping.effective_groups(conn))
    camera_b = conn.execute("SELECT camera_id FROM cameras WHERE model = 'Body B'").fetchone()[0]
    grouping.set_clock_offset(conn, camera_b, CAMERA_B_CORRECTION_S)
    groups = grouping.effective_groups(conn)
    assert sorted(sorted(g.photo_ids) for g in groups) == before
    order = [g.photo_ids[0] for g in groups]
    b = order.index(ids["cardB/DSC_0001.jpg"])
    # camera b has no subseconds, so its burst lands right before or after the pose it covers
    assert ids["cardA/DSC_0025.jpg"] in (order[b - 1], order[b + 1])


def test_undated_photo_sits_by_its_burst_as_a_close_call(tmp_path):
    src, t0 = tmp_path / "photos", 1_800_000_000.0

    def save(folder, n, camera, t):
        im = Image.new("RGB", (96, 64), (n * 37 % 256, n * 91 % 256, 90))
        synthetic.save(im, src / folder / f"DSC_{n:04d}.jpg", camera, None if t is None else t0 + t, None, True)

    for n in range(1, 11):  # bursts 1-5 and 6-10; frame 8 lost its time
        save("cardA", n, ("Synthetic", "Body A", "A0001"), None if n == 8 else (n > 5) * 10 + (n - 1) % 5 * 0.5)
    for n in range(1, 5):  # a second camera starts a burst between frames 6 and 7
        save("cardB", n, ("Synthetic", "Body B", "B0002"), 10.2 + (n - 1) * 0.5)
    (src / "phone").mkdir()
    Image.new("RGB", (64, 64)).save(src / "phone" / "IMG_0001.jpg")  # no exif at all: nothing to sit by
    project = Project.create(tmp_path / "project", src)
    try:
        conn = project.conn
        run_import(project)
        grouping.run_grouping(conn, "time")
        ids = ids_by_path(project)
        path = {pid: p for p, pid in ids.items()}

        def sheet():
            return [[path[p].split("/")[0] + " " + path[p][-8:-4] for p in g.photo_ids] for g in
                    grouping.effective_groups(conn)]

        a, b = "cardA ", "cardB "
        assert sheet() == [
            [a + "0001", a + "0002", a + "0003", a + "0004", a + "0005"],
            [a + "0006", a + "0007", a + "0009", a + "0010"],
            [a + "0008"],
            [b + "0001", b + "0002", b + "0003", b + "0004"],
            ["phone 0001"],
        ]
        calls = grouping.uncertain_neighbours(conn)
        assert (ids["cardA/DSC_0007.jpg"], ids["cardA/DSC_0008.jpg"], "placed by its file number") \
            in calls
        assert not any(call[1] == ids["phone/IMG_0001.jpg"] for call in calls)

        grouping.merge(conn, [ids["cardA/DSC_0008.jpg"], ids["cardA/DSC_0006.jpg"]])  # M on it
        assert sheet()[1] == [a + "0006", a + "0007", a + "0008", a + "0009", a + "0010"]
    finally:
        project.close()


# cameras joined by hand


def twin_cameras(project):
    return dict(project.conn.execute("SELECT label, camera_id FROM cameras"))


def sizes(conn):
    return sorted(len(g.photo_ids) for g in grouping.effective_groups(conn))


def test_joined_cameras_share_a_lane_and_a_clock(tmp_path):
    src = tmp_path / "photos"
    one_body_two_folders(src)
    project = Project.create(tmp_path / "project", src)
    try:
        conn = project.conn
        run_import(project)
        cams = twin_cameras(project)
        ceremony, portraits = cams["Twin (cam1/ceremony)"], cams["Twin (cam1/portraits)"]
        grouping.run_grouping(conn, "time")
        assert sizes(conn) == [3, 3]  # one burst cut at the folder change

        assert grouping.set_joins(conn, {portraits: ceremony})
        assert not grouping.set_joins(conn, {portraits: ceremony})
        gid = grouping.run_grouping(conn, "time")
        assert sizes(conn) == [6]
        lanes = json.loads(conn.execute("SELECT lanes FROM grouping_runs WHERE grouping_id = ?", (gid,)).fetchone()[0])
        assert lanes == {str(ceremony): ceremony, str(portraits): ceremony}

        grouping.set_clock_offset(conn, portraits, 30.0)
        offsets = dict(conn.execute("SELECT camera_id, clock_offset_s FROM cameras"))
        assert offsets == {ceremony: 30.0, portraits: 0.0}

        one_body_two_folders(src, frames=range(6, 7))  # a later photo in the joined folder
        run_import(project)
        assert twin_cameras(project) == cams
        grouping.run_grouping(conn, "time")
        assert sizes(conn) == [7]

        assert grouping.set_joins(conn, {portraits: None})
        grouping.run_grouping(conn, "time")
        assert sizes(conn) == [3, 4]
    finally:
        project.close()


def test_joins_follow_chains_and_refuse_loops(project):
    conn = project.conn
    with conn:
        ids = [
            conn.execute("INSERT INTO cameras (key, label) VALUES (?, ?)", (k, k)).lastrowid for k in ("a", "b", "c")
        ]
    a, b, c = ids
    grouping.set_joins(conn, {a: b, b: c})
    assert grouping.camera_lanes(conn) == {a: c, b: c, c: c}
    with pytest.raises(ValueError, match="^(b and c|c and b) are each set as the same camera as the other"):
        grouping.set_joins(conn, {b: c, c: b})
    with pytest.raises(ValueError, match="in a circle"):
        grouping.set_joins(conn, {a: b, b: c, c: a})
    with pytest.raises(ValueError, match="itself"):
        grouping.set_joins(conn, {a: a})
    assert grouping.camera_lanes(conn) == {a: c, b: c, c: c}  # a refused change leaves the joins as they were
    grouping.set_joins(conn, {a: None, b: None, c: a})  # swap which camera leads
    assert grouping.camera_lanes(conn) == {a: a, b: b, c: a}
