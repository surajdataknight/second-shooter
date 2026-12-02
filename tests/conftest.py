import hashlib
import shutil
from pathlib import Path

import pytest

from second_shooter import synthetic
from second_shooter.project import Project


@pytest.fixture(scope="session")
def shoot_template(tmp_path_factory) -> synthetic.Shoot:
    return synthetic.make_shoot(tmp_path_factory.mktemp("template") / "photos")


@pytest.fixture
def shoot(shoot_template, tmp_path) -> synthetic.Shoot:
    """a fresh copy of the generated shoot, safe to change."""
    root = tmp_path / "photos"
    shutil.copytree(shoot_template.root, root)
    return synthetic.Shoot(
        root, dict(shoot_template.truth), dict(shoot_template.bursts),
        list(shoot_template.broken), list(shoot_template.copies),
    )


@pytest.fixture
def project(shoot, tmp_path):
    p = Project.create(tmp_path / "project", shoot.root)
    yield p
    p.close()


def tree_checksums(root: Path) -> dict[str, tuple[str, int]]:
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[path.relative_to(root).as_posix()] = (
                hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns,
            )
    return out
