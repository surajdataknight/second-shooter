import pytest

from second_shooter import grouping
from second_shooter.grouping import Frame, Settings, group_frames, uncertain
from second_shooter.importer import run_import
from second_shooter.synthetic import CAMERA_B_CORRECTION_S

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
