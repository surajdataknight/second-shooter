"""burst grouping per camera: capture time alone, or time plus a 64-bit perceptual hash.

a frame joins the open group when it is within gap_s of the previous frame, within span_s of the
group's first frame and (with the hash) within max_bits of both. the numbers are starting
hypotheses, stored with every run so a result can be reproduced.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass

from . import __version__
from .project import now_iso

METHODS = ("time", "time+phash")


@dataclass(frozen=True)
class Settings:
    gap_s: float = 2.0
    span_s: float = 6.0
    max_bits: int = 10


@dataclass
class Frame:
    photo_id: str
    camera_id: int
    capture_s: float | None
    seq_no: int | None
    phash: int
    path: str = ""


@dataclass
class Member:
    photo_id: str
    group_no: int
    pos: int
    gap_s: float | None
    bits_prev: int | None
    bits_first: int | None
    reason: str


@dataclass
class Group:
    key: tuple
    photo_ids: list[str]
    manual: bool


def lane_order(f: Frame) -> tuple:
    """capture time, then sequence number for same-second frames; undated frames last."""
    return (
        f.capture_s is None,
        f.capture_s if f.capture_s is not None else 0.0,
        f.seq_no is None,
        f.seq_no or 0,
        f.path,
    )


def bits(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def group_frames(frames: list[Frame], method: str, settings: Settings = Settings()) -> list[Member]:
    """members in lane order: group_no rises along each lane, lanes one after another."""
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}")
    lanes: dict[int, list[Frame]] = defaultdict(list)
    for f in frames:
        lanes[f.camera_id].append(f)
    members: list[Member] = []
    group_no = 0
    for camera_id in sorted(lanes):
        first = prev = None
        pos = 0
        for f in sorted(lanes[camera_id], key=lane_order):
            if f.capture_s is None:
                group_no += 1
                members.append(Member(f.photo_id, group_no, 0, None, None, None, "no_time"))
                continue
            if prev is None:
                group_no += 1
                first = prev = f
                pos = 0
                members.append(Member(f.photo_id, group_no, 0, None, None, None, "start"))
                continue
            gap = round(f.capture_s - prev.capture_s, 3)
            span = round(f.capture_s - first.capture_s, 3)
            bp, bf = bits(f.phash, prev.phash), bits(f.phash, first.phash)
            if gap > settings.gap_s:
                reason = "gap"
            elif span > settings.span_s:
                reason = "span"
            elif method == "time+phash" and bp > settings.max_bits:
                reason = "bits_prev"
            elif method == "time+phash" and bf > settings.max_bits:
                reason = "bits_first"
            else:
                reason = "joined"
            if reason == "joined":
                pos += 1
            else:
                group_no += 1
                first = f
                pos = 0
            members.append(Member(f.photo_id, group_no, pos, gap, bp, bf, reason))
            prev = f
    return members


def uncertain(
    members: list[Member], method: str, settings: Settings, time_margin_s: float = 0.5, bits_margin: int = 2
) -> list[tuple[str, str, str]]:
    """neighbour pairs (previous, frame, why) whose join or break was a close call."""
    out = []
    for prev, m in zip(members, members[1:]):
        if m.reason in ("start", "no_time"):
            continue
        if m.reason == "span":
            why = "cut by the span limit"
        elif abs(m.gap_s - settings.gap_s) <= time_margin_s:
            why = f"gap {m.gap_s:.2f} s is near {settings.gap_s:g} s"
        elif method == "time+phash" and m.reason != "gap" and (
            abs(m.bits_prev - settings.max_bits) <= bits_margin
            or abs(m.bits_first - settings.max_bits) <= bits_margin
        ):
            why = f"look difference {m.bits_prev}/{m.bits_first} bits is near {settings.max_bits}"
        else:
            continue
        out.append((prev.photo_id, m.photo_id, why))
    return out


# database side


def load_frames(conn: sqlite3.Connection) -> list[Frame]:
    """photos with at least one readable file present."""
    rows = conn.execute(
        "SELECT p.photo_id, p.camera_id, p.capture_s, p.seq_no, p.phash, MIN(f.rel_path) AS path "
        "FROM photos p JOIN files f ON f.photo_id = p.photo_id AND f.status = 'ok' "
        "GROUP BY p.photo_id"
    )
    return [
        Frame(r["photo_id"], r["camera_id"], r["capture_s"], r["seq_no"], int(r["phash"], 16), r["path"])
        for r in rows
    ]


def run_grouping(
    conn: sqlite3.Connection, method: str = "time+phash", settings: Settings = Settings(), activate: bool = True
) -> int:
    members = group_frames(load_frames(conn), method, settings)
    offsets = {str(r["camera_id"]): r["clock_offset_s"] for r in conn.execute("SELECT * FROM cameras")}
    versions = sorted(r[0] for r in conn.execute("SELECT DISTINCT hash_version FROM photos"))
    with conn:
        gid = conn.execute(
            "INSERT INTO grouping_runs (created_at, method, settings, hash_version, clock_offsets, app_version) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (now_iso(), method, json.dumps(asdict(settings)), ",".join(versions), json.dumps(offsets), __version__),
        ).lastrowid
        conn.executemany(
            "INSERT INTO auto_members (grouping_id, photo_id, group_no, pos, gap_s, bits_prev, bits_first, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(gid, m.photo_id, m.group_no, m.pos, m.gap_s, m.bits_prev, m.bits_first, m.reason) for m in members],
        )
        if activate:
            conn.execute("UPDATE grouping_runs SET active = (grouping_id = ?)", (gid,))
    return gid


def active_grouping(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT grouping_id FROM grouping_runs WHERE active = 1").fetchone()
    return row[0] if row else None


def stored_members(conn: sqlite3.Connection, grouping_id: int) -> list[Member]:
    rows = conn.execute(
        "SELECT * FROM auto_members WHERE grouping_id = ? ORDER BY group_no, pos", (grouping_id,)
    )
    return [
        Member(r["photo_id"], r["group_no"], r["pos"], r["gap_s"], r["bits_prev"], r["bits_first"], r["reason"])
        for r in rows
    ]


def uncertain_neighbours(conn: sqlite3.Connection, grouping_id: int | None = None) -> list[tuple[str, str, str]]:
    gid = grouping_id or active_grouping(conn)
    if gid is None:
        return []
    run = conn.execute("SELECT method, settings FROM grouping_runs WHERE grouping_id = ?", (gid,)).fetchone()
    return uncertain(stored_members(conn, gid), run["method"], Settings(**json.loads(run["settings"])))


def effective_groups(conn: sqlite3.Connection, grouping_id: int | None = None) -> list[Group]:
    """automatic groups with the user's manual groups laid over them, in display order."""
    gid = grouping_id or active_grouping(conn)
    frames = {f.photo_id: f for f in load_frames(conn)}
    auto = {}
    if gid is not None:
        auto = dict(conn.execute("SELECT photo_id, group_no FROM auto_members WHERE grouping_id = ?", (gid,)))
    manual = dict(conn.execute("SELECT photo_id, mgroup FROM manual_groups"))
    offsets = dict(conn.execute("SELECT camera_id, clock_offset_s FROM cameras"))

    def order(f: Frame) -> tuple:
        t = None if f.capture_s is None else f.capture_s + offsets.get(f.camera_id, 0.0)
        return (t is None, t if t is not None else math.inf, f.camera_id, f.seq_no is None, f.seq_no or 0, f.path)

    buckets: dict[tuple, list[Frame]] = defaultdict(list)
    for pid, f in frames.items():
        if pid in manual:
            key = ("m", manual[pid])
        elif pid in auto:
            key = ("a", auto[pid])
        else:
            key = ("new", pid)
        buckets[key].append(f)
    groups = [
        Group(key, [f.photo_id for f in sorted(fs, key=order)], key[0] == "m") for key, fs in buckets.items()
    ]
    groups.sort(key=lambda g: order(frames[g.photo_ids[0]]))
    return groups


def _record_edit(conn: sqlite3.Connection, kind: str, after: dict[str, int]) -> int:
    manual = dict(conn.execute("SELECT photo_id, mgroup FROM manual_groups"))
    before = {pid: manual.get(pid) for pid in after}
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO manual_groups (photo_id, mgroup) VALUES (?, ?)", list(after.items())
        )
        return conn.execute(
            "INSERT INTO group_edits (at, kind, before, after) VALUES (?, ?, ?, ?)",
            (now_iso(), kind, json.dumps(before), json.dumps(after)),
        ).lastrowid


def _next_mgroup(conn: sqlite3.Connection) -> int:
    return (conn.execute("SELECT MAX(mgroup) FROM manual_groups").fetchone()[0] or 0) + 1


def _group_of(groups: list[Group], photo_id: str) -> Group:
    for g in groups:
        if photo_id in g.photo_ids:
            return g
    raise KeyError(f"photo {photo_id} is not in any group")


def split(conn: sqlite3.Connection, photo_id: str) -> int:
    """start a new group at photo_id; both halves become manual groups."""
    g = _group_of(effective_groups(conn), photo_id)
    i = g.photo_ids.index(photo_id)
    if i == 0:
        raise ValueError("this photo already starts its group")
    a = _next_mgroup(conn)
    after = {pid: a for pid in g.photo_ids[:i]} | {pid: a + 1 for pid in g.photo_ids[i:]}
    return _record_edit(conn, "split", after)


def merge(conn: sqlite3.Connection, photo_ids: list[str]) -> int:
    """join the groups holding these photos into one manual group."""
    groups = effective_groups(conn)
    chosen = {id(g): g for g in (_group_of(groups, pid) for pid in photo_ids)}
    if len(chosen) < 2:
        raise ValueError("pick photos from at least two groups")
    m = _next_mgroup(conn)
    return _record_edit(conn, "merge", {pid: m for g in chosen.values() for pid in g.photo_ids})


def set_clock_offset(conn: sqlite3.Connection, camera_id: int, seconds: float) -> None:
    with conn:
        conn.execute("UPDATE cameras SET clock_offset_s = ? WHERE camera_id = ?", (seconds, camera_id))
