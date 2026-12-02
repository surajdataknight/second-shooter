import pytest

from second_shooter.project import Project, ProjectError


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


def test_open_needs_a_project(tmp_path):
    with pytest.raises(ProjectError, match="no project"):
        Project.open(tmp_path)
