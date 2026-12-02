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


def make_v1_project(folder, source):
    """a project as the first version of the tables left it."""
    v1 = SCHEMA.replace(",\n    joined_to      INTEGER REFERENCES cameras (camera_id)", "")
    v1 = v1.replace("    lanes         TEXT,\n", "")
    assert "joined_to      INTEGER" not in v1 and "lanes         TEXT" not in v1
    v1 += "CREATE TABLE camera_folders (folder TEXT PRIMARY KEY, camera_id INTEGER NOT NULL REFERENCES cameras);\n"
    (folder / "cache" / "thumbs").mkdir(parents=True)
    (folder / "exports").mkdir()
    conn = sqlite3.connect(folder / DB_NAME)
    with conn:
        conn.executescript(v1)
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [("schema_version", "1"), ("source_root", str(source)), ("created_at", "x"), ("app_version", "0.1.0")],
        )
        conn.execute("INSERT INTO cameras (key, label, clock_offset_s) VALUES ('k', 'Body', 90)")
    conn.close()


def columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def test_older_project_is_brought_up_to_date(shoot, tmp_path):
    folder = tmp_path / "project"
    make_v1_project(folder, shoot.root)
    project = Project.open(folder)
    try:
        conn = project.conn
        assert project.meta("schema_version") == "2"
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


def test_newer_project_is_refused(project):
    with project.conn:
        project.conn.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    folder = project.folder
    project.close()
    with pytest.raises(ProjectError, match="schema 3 is not supported"):
        Project.open(folder)
