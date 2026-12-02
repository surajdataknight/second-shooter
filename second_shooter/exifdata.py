"""capture metadata from exif."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from PIL import ExifTags, Image

MAKE = 0x010F
MODEL = 0x0110
ORIENTATION = 0x0112
DATETIME_ORIGINAL = 0x9003
OFFSET_TIME_ORIGINAL = 0x9011
SUBSEC_TIME_ORIGINAL = 0x9291
BODY_SERIAL = 0xA431

EPOCH = datetime(1970, 1, 1)
_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")
_SEQ = re.compile(r"\d{3,}")


@dataclass
class Capture:
    make: str | None = None
    model: str | None = None
    serial: str | None = None
    orientation: int = 1
    dt_original: str | None = None
    subsec: str | None = None
    time_offset: str | None = None
    capture_s: float | None = None


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii", "ignore")
    text = str(value).replace("\x00", "").strip()
    return text or None


def parse_capture(dt_original: str | None, subsec: str | None, offset: str | None) -> float | None:
    """seconds since 1970; utc when an offset is given, otherwise the camera's local clock."""
    if not dt_original:
        return None
    try:
        dt = datetime.strptime(dt_original[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    seconds = (dt - EPOCH).total_seconds()
    digits = "".join(ch for ch in (subsec or "") if ch.isdigit())
    if digits:
        seconds += int(digits) / 10 ** len(digits)
    match = _OFFSET.fullmatch((offset or "").strip())
    if match:
        sign = 1 if match.group(1) == "+" else -1
        seconds -= sign * (int(match.group(2)) * 3600 + int(match.group(3)) * 60)
    return seconds


def read_capture(exif: Image.Exif) -> Capture:
    sub = exif.get_ifd(ExifTags.IFD.Exif)
    orientation = exif.get(ORIENTATION, 1)
    if not isinstance(orientation, int) or not 1 <= orientation <= 8:
        orientation = 1
    cap = Capture(
        make=_text(exif.get(MAKE)),
        model=_text(exif.get(MODEL)),
        serial=_text(sub.get(BODY_SERIAL)),
        orientation=orientation,
        dt_original=_text(sub.get(DATETIME_ORIGINAL)),
        subsec=_text(sub.get(SUBSEC_TIME_ORIGINAL)),
        time_offset=_text(sub.get(OFFSET_TIME_ORIGINAL)),
    )
    cap.capture_s = parse_capture(cap.dt_original, cap.subsec, cap.time_offset)
    return cap


def sequence_number(filename_stem: str) -> int | None:
    """the last run of three or more digits in a file name, e.g. DSC_01234 -> 1234."""
    runs = _SEQ.findall(filename_stem)
    return int(runs[-1]) if runs else None
