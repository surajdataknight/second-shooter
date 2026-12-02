"""a generated, labeled shoot for tests and demos: drawn scenes, no real photographs.

it holds the hard cases from the brief: a walk longer than the span limit, a retake of the same
walk, a pose change right after another pose, a hesitation, two quick retakes against the same
background, a rotated frame, a singleton, an undated frame, a second camera with a wrong clock and
no subseconds, duplicate file names in two folders, a byte-identical copy and broken files.
"""

from __future__ import annotations

import random
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from PIL import ExifTags, Image, ImageChops, ImageDraw, ImageEnhance

from .exifdata import (
    BODY_SERIAL,
    DATETIME_ORIGINAL,
    EPOCH,
    MAKE,
    MODEL,
    OFFSET_TIME_ORIGINAL,
    ORIENTATION,
    SUBSEC_TIME_ORIGINAL,
)

W, H = 1200, 800
START = datetime(2026, 11, 20, 16, 30, 0)
CAMERA_B_FAST_S = 90.0
# camera a writes +05:30, camera b writes local time 90 s fast with no offset
CAMERA_B_CORRECTION_S = -(5.5 * 3600 + CAMERA_B_FAST_S)


@dataclass
class Shoot:
    root: Path
    truth: dict[str, str] = field(default_factory=dict)
    bursts: dict[str, str] = field(default_factory=dict)
    broken: list[str] = field(default_factory=list)
    copies: list[tuple[str, str]] = field(default_factory=list)


_backgrounds: dict[int, Image.Image] = {}


def background(seed: int) -> Image.Image:
    if seed in _backgrounds:
        return _backgrounds[seed]
    rng = random.Random(seed)
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    sky = [rng.randint(120, 230) for _ in range(3)]
    ground = tuple(rng.randint(40, 150) for _ in range(3))
    horizon = rng.randint(int(H * 0.35), int(H * 0.6))
    for y in range(horizon):
        f = 1 - 0.35 * y / horizon
        d.line([(0, y), (W, y)], fill=tuple(int(c * f) for c in sky))
    d.rectangle([0, horizon, W, H], fill=ground)
    for _ in range(rng.randint(3, 6)):
        x0, w = rng.randint(-100, W), rng.randint(80, 420)
        top = rng.randint(int(H * 0.08), horizon)
        color = tuple(rng.randint(20, 235) for _ in range(3))
        if rng.random() < 0.5:
            d.rectangle([x0, top, x0 + w, horizon + 20], fill=color)
        else:
            d.ellipse([x0, top, x0 + w, horizon + 60], fill=color)
    _backgrounds[seed] = im
    return im


def _figure(d: ImageDraw.ImageDraw, cx: float, foot_y: float, height: float, color) -> None:
    head = height * 0.13
    half = height * 0.15
    d.rectangle([cx - half, foot_y - height + 2 * head, cx + half, foot_y], fill=color)
    d.ellipse([cx - head, foot_y - height, cx + head, foot_y - height + 2 * head], fill=(222, 170, 110))


def render(seed: int, pose: str, cx: float, foot_y: float, height: float, rng: random.Random) -> Image.Image:
    im = background(seed).copy()
    d = ImageDraw.Draw(im)
    dress, suit = (185, 30, 45), (30, 40, 95)
    if pose == "walk":
        _figure(d, cx - 0.17 * height, foot_y, height, dress)
        _figure(d, cx + 0.17 * height, foot_y, height * 1.05, suit)
    elif pose == "face":
        _figure(d, cx - 0.1 * height, foot_y, height, dress)
        _figure(d, cx + 0.1 * height, foot_y, height * 1.05, suit)
    elif pose == "lift":
        _figure(d, cx, foot_y, height * 1.05, suit)
        _figure(d, cx + 0.05 * height, foot_y - 0.35 * height, height * 0.9, dress)
    else:
        raise ValueError(pose)
    im = ImageChops.offset(im, rng.randint(-4, 4), rng.randint(-4, 4))
    return ImageEnhance.Brightness(im).enhance(1 + rng.uniform(-0.03, 0.03))


def save(
    im: Image.Image,
    path: Path,
    camera: tuple[str, str, str | None],
    when: float | None,
    offset: str | None,
    subsec: bool,
    orientation: int = 1,
) -> None:
    make, model, serial = camera
    ex = Image.Exif()
    ex[MAKE], ex[MODEL] = make, model
    if orientation != 1:
        ex[ORIENTATION] = orientation
    sub = ex.get_ifd(ExifTags.IFD.Exif)
    if serial:
        sub[BODY_SERIAL] = serial
    if when is not None:
        dt = EPOCH + timedelta(seconds=when)
        sub[DATETIME_ORIGINAL] = dt.strftime("%Y:%m:%d %H:%M:%S")
        if subsec:
            sub[SUBSEC_TIME_ORIGINAL] = f"{dt.microsecond // 10000:02d}"
        if offset:
            sub[OFFSET_TIME_ORIGINAL] = offset
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, "JPEG", quality=88, exif=ex.tobytes())


def make_shoot(root: Path, seed: int = 7) -> Shoot:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    shoot = Shoot(root)
    cam_a = ("Synthetic", "Body A", "A0001")
    cam_b = ("Synthetic", "Body B", "B0002")
    t = (START - EPOCH).total_seconds()
    n = 0

    def shot(label, seed_bg, pose, cx, foot_y, height, when, orientation=1, folder="cardA", camera=cam_a,
             offset="+05:30", subsec=True):
        nonlocal n
        n += 1
        rel = f"{folder}/DSC_{n:04d}.jpg"
        im = render(seed_bg, pose, cx, foot_y, height, rng)
        if orientation == 6:
            im = im.transpose(Image.Transpose.ROTATE_90)
        save(im, root / rel, camera, when, offset, subsec, orientation)
        shoot.truth[rel] = label
        return rel

    shoot.bursts = {
        "W1": "walk toward the camera, 7.5 s, longer than the span limit",
        "W2": "retake of the same walk, 1.5 s after the first ends",
        "P1": "pose: facing each other",
        "P2": "new pose 1 s later, same background",
        "S1": "singleton",
        "H1": "slow side walk with a 2.6 s hesitation in the middle",
        "R1": "short burst whose third frame is stored rotated (exif orientation 6)",
        "Q1": "quick retake, first take",
        "Q2": "quick retake 1.2 s later, same pose and background, shifted slightly",
        "U1": "frame with no capture time",
        "B1": "second camera (no subseconds, no offset, clock 90 s fast), facing pose",
    }

    for i in range(16):  # W1
        p = i / 15
        shot("W1", 1, "walk", W * (0.45 + 0.1 * p), H * (0.62 + 0.33 * p), H * (0.35 + 0.45 * p), t)
        t += 0.5
    t += 1.0
    for i in range(8):  # W2
        p = i / 15
        shot("W2", 1, "walk", W * (0.45 + 0.1 * p), H * (0.62 + 0.33 * p), H * (0.35 + 0.45 * p), t)
        t += 0.5
    t += 2.5
    pose_a_start = t
    for i in range(5):  # P1
        shot("P1", 2, "face", W * 0.5 + 3 * i, H * 0.9, H * 0.6, t)
        t += 0.4
    t += 0.6
    for i in range(5):  # P2
        shot("P2", 2, "lift", W * 0.55 + 3 * i, H * 0.9, H * 0.6, t)
        t += 0.4
    t += 6.0
    shot("S1", 3, "face", W * 0.5, H * 0.85, H * 0.5, t)
    t += 5.0
    for i in range(8):  # H1
        shot("H1", 4, "walk", W * (0.3 + 0.02 * i), H * 0.85, H * 0.5, t)
        t += 0.5 if i != 3 else 2.6
    t += 4.0
    for i in range(4):  # R1
        shot("R1", 5, "face", W * 0.5 + 2 * i, H * 0.88, H * 0.55, t, orientation=6 if i == 2 else 1)
        t += 0.3
    t += 5.0
    for i in range(4):  # Q1
        shot("Q1", 6, "face", W * 0.4 + 2 * i, H * 0.88, H * 0.55, t)
        t += 0.3
    t += 0.9
    for i in range(4):  # Q2
        shot("Q2", 6, "face", W * 0.4 + 25 + 2 * i, H * 0.88, H * 0.55, t)
        t += 0.3
    t += 5.0
    shot("U1", 7, "walk", W * 0.5, H * 0.85, H * 0.5, None)

    n = 0  # camera b restarts its numbering: duplicate file names in another folder
    tb = pose_a_start + CAMERA_B_FAST_S
    for i in range(5):  # B1: local clock, no offset, no subseconds
        shot("B1", 8, "face", W * 0.45 + 4 * i, H * 0.9, H * 0.65, tb, folder="cardB", camera=cam_b,
             offset=None, subsec=False)
        tb += 0.5

    src = "cardA/DSC_0005.jpg"
    dup = "cardA-copy/DSC_0005.jpg"
    (root / dup).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / src, root / dup)
    shoot.truth[dup] = shoot.truth[src]
    shoot.copies.append((src, dup))

    good = (root / "cardA/DSC_0001.jpg").read_bytes()
    (root / "cardA/DSC_0999.jpg").write_bytes(good[: len(good) // 3])
    (root / "cardA/notes.jpg").write_bytes(b"this is not a picture\n")
    (root / "cardA/readme.txt").write_text("not a photo; the importer skips it\n")
    shoot.broken = ["cardA/DSC_0999.jpg", "cardA/notes.jpg"]
    return shoot
