"""the look check for grouping: dinov2-s/14 image vectors, compared by cosine similarity.

the model files are fetched once (python -m second_shooter --get-model) into a folder outside the repo and any photo
folder, checked against fixed sizes and checksums, and only read from disk after that: the app never goes online by
itself. without them, new projects group by time alone.
"""

from __future__ import annotations

import hashlib
import os
import threading
import urllib.request
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image

# the model is loaded from local files only
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

REPO = "facebook/dinov2-small"
REVISION = "ed25f3a31f01632728cabb09d1542f84ab7b0056"
# name: (bytes, sha256), for the revision above
FILES = {
    "config.json": (547, "1809f83e3bdb1609a501a610ad4a742f4fd8ae44d72ca4aa0df52d1f2ac8628d"),
    "preprocessor_config.json": (436, "14e780d86fa1861f8751f868d7f45425b5feb55c38ca26f152ca5097ab30f828"),
    "model.safetensors": (88_249_960, "ae1e99fcefd534ed978cdeb8326f08030c96e28b7a81ffcbc98a857c84d14be1"),
}
URL = "https://huggingface.co/{repo}/resolve/{revision}/{name}"
# vectors are taken from the import's 320 px thumbnail (importer.THUMB_PX); a new model or source gets a new version
VERSION = f"dinov2-small@{REVISION[:12]}/thumb320"
DIM = 384
GET_MODEL = r".\.venv\Scripts\python -m second_shooter --get-model"
MODELS_ENV = "SECOND_SHOOTER_MODELS"


class FetchError(Exception):
    """a model file that could not be fetched or did not match its checksum."""


def models_root() -> Path:
    if os.environ.get(MODELS_ENV):
        return Path(os.environ[MODELS_ENV])
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "SecondShooter" / "models"


def model_dir() -> Path:
    return models_root() / "dinov2-small" / REVISION


def model_ready() -> bool:
    """every model file is in place with its expected size (the checksums are checked when fetched)."""
    folder = model_dir()
    try:
        return all((folder / name).stat().st_size == size for name, (size, _) in FILES.items())
    except OSError:
        return False


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def fetch(say: Callable[[str], None] = print) -> Path:
    """download the model files that are missing or wrong, check each, and return their folder."""
    folder = model_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for name, (size, sha) in FILES.items():
        path = folder / name
        if path.is_file() and path.stat().st_size == size and sha256_of(path) == sha:
            say(f"{name}: already here")
            continue
        url = URL.format(repo=REPO, revision=REVISION, name=name)
        part = path.with_name(name + ".part")
        h = hashlib.sha256()
        got = 0
        shown = -1
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    tenth = got * 10 // size
                    if size > 1 << 20 and tenth != shown:
                        shown = tenth
                        say(f"{name}: {got / 1e6:.0f} of {size / 1e6:.0f} MB")
        except OSError as e:
            part.unlink(missing_ok=True)
            raise FetchError(f"could not download {name}: {e}") from None
        if got != size or h.hexdigest() != sha:
            part.unlink(missing_ok=True)
            raise FetchError(f"{name} did not match its checksum ({got} bytes); nothing was kept, try again")
        os.replace(part, path)
        say(f"{name}: saved")
    return folder


class Embedder:
    """the loaded model; one forward pass at a time."""

    def __init__(self, folder: Path):
        import torch
        from transformers import AutoImageProcessor, AutoModel
        from transformers.utils import logging

        logging.disable_progress_bar()
        self.torch = torch
        self.processor = AutoImageProcessor.from_pretrained(folder, local_files_only=True)
        self.model = AutoModel.from_pretrained(folder, local_files_only=True, use_safetensors=True).eval()
        self.lock = threading.Lock()

    def vectors(self, images: list[Image.Image]) -> np.ndarray:
        """one unit-length vector per image (the model's class token), as float32 rows."""
        with self.lock, self.torch.inference_mode():
            inputs = self.processor(images=[im.convert("RGB") for im in images], return_tensors="pt")
            out = self.model(**inputs).last_hidden_state[:, 0, :]
            out = self.torch.nn.functional.normalize(out.float(), dim=-1)
        return out.numpy().astype(np.float32)


_lock = threading.Lock()
_embedder: Embedder | None = None


def embedder() -> Embedder | None:
    """the model, loaded once on first use; None when it is not installed. safe from any thread."""
    global _embedder
    with _lock:
        if _embedder is None and model_ready():
            _embedder = Embedder(model_dir())
        return _embedder


def to_blob(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype="<f4").tobytes()


def from_blob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype="<f4")


def similarity(a: np.ndarray | None, b: np.ndarray | None) -> float | None:
    """cosine similarity of two unit vectors, rounded as stored; None when either is missing."""
    if a is None or b is None:
        return None
    return round(float(np.dot(a, b)), 3)
