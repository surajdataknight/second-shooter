import sqlite3
import subprocess
import sys

import pytest

from second_shooter import grouping
from second_shooter.importer import run_import
from second_shooter.project import DB_NAME, SCHEMA, Project, ProjectError


def test_refuses_project_inside_photo_folder(shoot):
    with pytest.raises(ProjectError, match="inside the photo folder"):
        Project.create(shoot.root / "cull", shoot.root)


def test_refuses_photo_folder_inside_project(shoot, tmp_path):
    with pytest.raises(ProjectError, match="photo folder must not be inside"):
        Project.create(tmp_path, shoot.root)


def test_refuses_project_inside_a_repository(shoot, tmp_path):
    repo = tmp_path / "code"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(ProjectError, match="code repository"):
        Project.create(repo / "cull", shoot.root)


def test_refuses_second_project_in_same_folder(project, shoot):
    with pytest.raises(ProjectError, match="already exists"):
        Project.create(project.folder, shoot.root)


def test_open_marks_unfinished_runs_interrupted(project):
    with project.conn:
        project.conn.execute("INSERT INTO import_runs (started_at, status) VALUES ('x', 'running')")
    folder = project.folder
    project.close()
    reopened = Project.open(folder)
    status = reopened.conn.execute("SELECT status FROM import_runs").fetchone()[0]
    reopened.close()
    assert status == "interrupted"


def test_second_open_is_refused_until_the_first_closes(project):
    with pytest.raises(ProjectError, match="already open"):
        Project.open(project.folder)
    folder = project.folder
    project.close()
    Project.open(folder).close()


def test_lock_held_by_another_program_and_let_go_when_it_dies(project):
    folder = project.folder
    project.close()
    holder = (
        "import sys, time\n"
        "from second_shooter.project import Project\n"
        "p = Project.open(sys.argv[1])\n"
        "print('open', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", holder, str(folder)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "open"
        with pytest.raises(ProjectError, match="already open"):
            Project.open(folder)
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    Project.open(folder).close()


def test_open_needs_a_project(tmp_path):
    with pytest.raises(ProjectError, match="no project"):
        Project.open(tmp_path)


def v3_schema() -> str:
    """the tables before the look model: two grouping methods, no similarities, no vectors."""
    v3 = SCHEMA.replace("'time', 'time+phash', 'time+dinov2'", "'time', 'time+phash'")
    v3 = v3.replace("    look_prev   REAL,\n    look_first  REAL,\n", "")
    v3 = v3[: v3.index("-- the look model's vector")] + v3[v3.index("-- photos the user placed by hand") :]
    assert "'time+dinov2')" not in v3 and "CREATE TABLE look_vectors" not in v3 and "look_prev   REAL" not in v3
    return v3


def v2_schema() -> str:
    """the tables before keep marks: edits were split and merge only, no keeps or exports."""
    v2 = v3_schema().replace("'split', 'merge', 'keep', 'unkeep', 'undo'", "'split', 'merge'")
    v2 = v2[: v2.index("-- pictures the user keeps")]
    assert "keeps" not in v2 and "exports" not in v2 and "'undo'" not in v2
    return v2


def make_old_project(folder, source, version: int):
    """a project as an older version of the tables left it."""
    tables = v3_schema() if version == 3 else v2_schema()
    if version == 1:
        tables = tables.replace(",\n    joined_to      INTEGER REFERENCES cameras (camera_id)", "")
        tables = tables.replace("    lanes         TEXT,\n", "")
        assert "joined_to      INTEGER" not in tables and "lanes         TEXT" not in tables
        tables += "CREATE TABLE camera_folders (folder TEXT PRIMARY KEY, camera_id INTEGER NOT NULL REFERENCES cameras);\n"
    (folder / "cache" / "thumbs").mkdir(parents=True)
    (folder / "exports").mkdir()
    conn = sqlite3.connect(folder / DB_NAME)
    with conn:
        conn.executescript(tables)
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [("schema_version", str(version)), ("source_root", str(source)), ("created_at", "x"),
             ("app_version", "0.1.0")],
        )
        conn.execute("INSERT INTO cameras (key, label, clock_offset_s) VALUES ('k', 'Body', 90)")
    conn.close()


def make_v1_project(folder, source):
    make_old_project(folder, source, 1)


def columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def test_older_project_is_brought_up_to_date(shoot, tmp_path):
    folder = tmp_path / "project"
    make_v1_project(folder, shoot.root)
    project = Project.open(folder)
    try:
        conn = project.conn
        assert project.meta("schema_version") == "4"
        assert "joined_to" in columns(conn, "cameras") and "lanes" in columns(conn, "grouping_runs")
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'camera_folders'").fetchone() is None
        assert [tuple(r) for r in conn.execute("SELECT label, clock_offset_s, joined_to FROM cameras")] == [
            ("Body", 90.0, None)
        ]
        run_import(project)
        grouping.run_grouping(conn)
        assert grouping.effective_groups(conn)
    finally:
        project.close()


def test_failed_update_leaves_the_project_as_it_was(shoot, tmp_path):
    folder = tmp_path / "project"
    make_v1_project(folder, shoot.root)
    conn = sqlite3.connect(folder / DB_NAME)
    with conn:
        conn.execute("DROP TABLE camera_folders")  # the last step will fail
    conn.close()
    for _ in range(2):  # the lock is let go, so a second try reaches the same error
        with pytest.raises(ProjectError, match="up to date: no such table: camera_folders"):
            Project.open(folder)
    conn = sqlite3.connect(folder / DB_NAME)
    assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "1"
    assert "joined_to" not in columns(conn, "cameras")
    conn.close()


def test_v2_project_keeps_its_edits_and_gains_keeps(shoot, tmp_path):
    folder = tmp_path / "project"
    make_old_project(folder, shoot.root, 2)
    conn = sqlite3.connect(folder / DB_NAME)
    with conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executemany(
            "INSERT INTO group_edits VALUES (?, 'x', ?, ?, ?, NULL)",
            [(1, "split", '{"a": null}', '{"a": 1}'), (2, "merge", '{"a": 1}', '{"a": 2}'),
             (3, "split", '{"b": null}', '{"b": 3}')],
        )
        conn.execute("UPDATE group_edits SET undone_by = 3 WHERE edit_id = 2")
    conn.close()
    project = Project.open(folder)
    try:
        conn = project.conn
        assert project.meta("schema_version") == "4"
        rows = [tuple(r) for r in conn.execute("SELECT edit_id, kind, after, undone_by FROM group_edits ORDER BY edit_id")]
        assert rows == [(1, "split", '{"a": 1}', None), (2, "merge", '{"a": 2}', 3), (3, "split", '{"b": 3}', None)]
        assert columns(conn, "keeps") == ["photo_id", "at"]
        assert columns(conn, "exports") == ["export_id", "at", "file", "rows", "missing", "sha256"]
        with conn:
            conn.execute("INSERT INTO group_edits (at, kind, before, after) VALUES ('x', 'undo', '{}', '{}')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO group_edits (at, kind, before, after) VALUES ('x', 'rename', '{}', '{}')")
        with pytest.raises(sqlite3.IntegrityError):  # undone_by still names a row of the history
            conn.execute("UPDATE group_edits SET undone_by = 99 WHERE edit_id = 1")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        project.close()


def test_v3_project_keeps_its_groups_and_gains_the_look_model(shoot, tmp_path):
    folder = tmp_path / "project"
    make_old_project(folder, shoot.root, 3)
    conn = sqlite3.connect(folder / DB_NAME)
    with conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("INSERT INTO import_runs (run_id, started_at, status) VALUES (1, 'x', 'done')")
        conn.execute(
            "INSERT INTO photos (photo_id, sha256, byte_size, camera_id, width, height, phash, hash_version, first_run) "
            "VALUES ('p1', 's1', 1, 1, 4, 3, '0', 'h', 1)"
        )
        conn.execute(
            "INSERT INTO grouping_runs VALUES (7, 'x', 'time+phash', '{\"gap_s\": 3.0}', 'h', '{}', '{}', '0.1.0', 1)"
        )
        conn.execute("INSERT INTO auto_members VALUES (7, 'p1', 1, 0, NULL, NULL, NULL, 'start')")
    conn.close()
    project = Project.open(folder)
    try:
        conn = project.conn
        assert project.meta("schema_version") == "4"
        # the copied table keeps its runs, and the rows pointing at them survive the copy
        assert [tuple(r) for r in conn.execute("SELECT grouping_id, method, settings, active FROM grouping_runs")] == [
            (7, "time+phash", '{"gap_s": 3.0}', 1)
        ]
        assert [tuple(r) for r in conn.execute("SELECT grouping_id, photo_id, reason, look_prev FROM auto_members")] == [
            (7, "p1", "start", None)
        ]
        assert columns(conn, "look_vectors") == ["photo_id", "version", "vector"]
        with conn:
            conn.execute(
                "INSERT INTO grouping_runs (created_at, method, settings, clock_offsets, app_version) "
                "VALUES ('x', 'time+dinov2', '{}', '{}', '0.1.0')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO grouping_runs (created_at, method, settings, clock_offsets, app_version) "
                "VALUES ('x', 'colour', '{}', '{}', '0.1.0')"
            )
        with pytest.raises(sqlite3.IntegrityError):  # members still point at a run
            conn.execute("INSERT INTO auto_members VALUES (99, 'p1', 1, 0, NULL, NULL, NULL, 'start', NULL, NULL)")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        project.close()


def test_newer_project_is_refused(project):
    with project.conn:
        project.conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
    folder = project.folder
    project.close()
    with pytest.raises(ProjectError, match="schema 5 is not supported"):
        Project.open(folder)
