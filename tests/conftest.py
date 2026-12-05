import hashlib
import os
import shutil
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from second_shooter import looks, synthetic
from second_shooter.project import Project

TWIN = ("Synthetic", "Twin", None)
# where --get-model puts the look model on this pc, before the tests point the app elsewhere
INSTALLED_MODELS = looks.models_root()


@pytest.fixture(autouse=True, scope="session")
def no_look_model(tmp_path_factory):
    """tests, and the engines the window tests start, see no look model unless a test asks for one."""
    old = os.environ.get(looks.MODELS_ENV)
    os.environ[looks.MODELS_ENV] = str(tmp_path_factory.mktemp("no-models"))
    yield
    if old is None:
        os.environ.pop(looks.MODELS_ENV, None)
    else:
        os.environ[looks.MODELS_ENV] = old


class FakeEmbedder:
    """stands in for the model: a vector from the thumbnail's coarse grey layout, so alike pictures score high."""

    def __init__(self):
        self.calls = 0

    def vectors(self, images):
        self.calls += 1
        out = []
        for im in images:
            v = np.asarray(im.convert("L").resize((8, 8)), dtype=np.float32).ravel()
            v = v - v.mean()
            out.append(v / (np.linalg.norm(v) or 1.0))
        return np.array(out, dtype=np.float32)


@pytest.fixture
def fake_model(monkeypatch) -> FakeEmbedder:
    fake = FakeEmbedder()
    monkeypatch.setattr(looks, "model_ready", lambda: True)
    monkeypatch.setattr(looks, "embedder", lambda: fake)
    return fake


@pytest.fixture
def installed_model(monkeypatch):
    """the real look model, where --get-model put it; skipped when it is not there."""
    monkeypatch.setenv(looks.MODELS_ENV, str(INSTALLED_MODELS))
    if not looks.model_ready():
        pytest.skip(f"the look model is not installed: {looks.GET_MODEL}")
    return looks.model_dir()


def one_body_two_folders(src: Path, t0: float = 1_800_000_000.0, frames: range = range(6)) -> None:
    """one camera with no serial number; its burst runs from one of the photographer's folders into another."""
    for i in frames:
        folder = "cam1/ceremony" if i < 3 else "cam1/portraits"
        im = Image.new("RGB", (96, 64), (100 + i, 100, 100))
        synthetic.save(im, src / folder / f"TWN_{i:04d}.jpg", TWIN, t0 + i * 0.5, None, True)


def save_with_preview(
    picture: Image.Image, path: Path, camera: tuple[str, str, str | None], when: float, orientation: int = 1
) -> Image.Image:
    """the picture with the exif synthetic.save writes, then a smaller preview of another scene after it, as many
    sony and nikon bodies write their jpegs; pillow reads such a file as mpo. returns the preview."""
    synthetic.save(picture, path, camera, when, "+05:30", True, orientation)
    with Image.open(path) as im:
        exif = im.info["exif"]
    preview = synthetic.background(2).resize((480, 320))
    picture.save(path, "MPO", save_all=True, append_images=[preview], quality=88, exif=exif)
    return preview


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
