"""burst grouping per camera: capture time alone, or time plus a look check.

a frame joins the open group when it is within gap_s of the previous frame, within span_s of the
group's first frame and, with a look check, looks like both: with the 64-bit perceptual hash, within
max_bits of each; with the dinov2 model (looks.py), a cosine similarity of at least min_look to each.
a frame or neighbour with no model vector joins on time alone. the numbers are starting hypotheses,
stored with every run so a result can be reproduced.
"""

from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import asdict, dataclass, field

import numpy as np

from . import __version__, looks
from .project import now_iso

LOOK_METHOD = "time+dinov2"
METHODS = ("time", "time+phash", LOOK_METHOD)


@dataclass(frozen=True)
class Settings:
    gap_s: float = 2.0
    span_s: float = 6.0
    max_bits: int = 10
    min_look: float = 0.5


@dataclass
class Frame:
    photo_id: str
    lane: int  # the photo's camera, or the camera it was joined to
    capture_s: float | None
    seq_no: int | None
    phash: int
    path: str = ""
    look: np.ndarray | None = field(default=None, compare=False, repr=False)


@dataclass
class Member:
    photo_id: str
    group_no: int
    pos: int
    gap_s: float | None
    bits_prev: int | None
    bits_first: int | None
    reason: str
    look_prev: float | None = None
    look_first: float | None = None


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
        lanes[f.lane].append(f)
    members: list[Member] = []
    group_no = 0
    for lane in sorted(lanes):
        first = prev = None
        pos = 0
        for f in sorted(lanes[lane], key=lane_order):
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
            lp, lf = looks.similarity(f.look, prev.look), looks.similarity(f.look, first.look)
            if gap > settings.gap_s:
                reason = "gap"
            elif span > settings.span_s:
                reason = "span"
            elif method == "time+phash" and bp > settings.max_bits:
                reason = "bits_prev"
            elif method == "time+phash" and bf > settings.max_bits:
                reason = "bits_first"
            elif method == LOOK_METHOD and lp is not None and lp < settings.min_look:
                reason = "look_prev"
            elif method == LOOK_METHOD and lf is not None and lf < settings.min_look:
                reason = "look_first"
            else:
                reason = "joined"
            if reason == "joined":
                pos += 1
            else:
                group_no += 1
                first = f
                pos = 0
            members.append(Member(f.photo_id, group_no, pos, gap, bp, bf, reason, lp, lf))
            prev = f
    return members


def uncertain(
    members: list[Member], method: str, settings: Settings, time_margin_s: float = 0.5, bits_margin: int = 2,
    look_margin: float = 0.05,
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
        elif method == LOOK_METHOD and m.reason != "gap" and any(
            v is not None and abs(v - settings.min_look) <= look_margin for v in (m.look_prev, m.look_first)
        ):
            why = f"look similarity {_two(m.look_prev)}/{_two(m.look_first)} is near {settings.min_look:g}"
        else:
            continue
        out.append((prev.photo_id, m.photo_id, why))
    return out


def _two(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def folder_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def anchors(frames: list[Frame]) -> dict[str, tuple[str, int]]:
    """undated frame -> (the dated frame it sits by, 1 after it or -1 before it), found by file number.

    the dated frame of the same lane and folder with the nearest lower file number, else the nearest higher one;
    a folder with no dated frame of that lane uses the lane's other folders. frames without a file number get none.
    """
    pools: dict[tuple, list[Frame]] = defaultdict(list)
    for f in frames:
        if f.capture_s is not None and f.seq_no is not None:
            pools[f.lane, folder_of(f.path)].append(f)
            pools[f.lane, None].append(f)
    for pool in pools.values():
        pool.sort(key=lambda f: (f.seq_no, f.capture_s, f.path))
    numbers = {key: [f.seq_no for f in pool] for key, pool in pools.items()}
    out = {}
    for u in frames:
        if u.capture_s is not None or u.seq_no is None:
            continue
        key = (u.lane, folder_of(u.path))
        if key not in pools:
            key = (u.lane, None)
            if key not in pools:
                continue
        pool, nums = pools[key], numbers[key]
        i = bisect_right(nums, u.seq_no)
        if i:
            out[u.photo_id] = (pool[bisect_left(nums, nums[i - 1])].photo_id, 1)
        else:
            out[u.photo_id] = (pool[0].photo_id, -1)
    return out


# database side


def load_frames(conn: sqlite3.Connection, look_version: str | None = None) -> list[Frame]:
    """photos with at least one readable file present; with look_version, each with its model vector if it has one."""
    vectors = {}
    if look_version is not None:
        vectors = {
            pid: looks.from_blob(blob)
            for pid, blob in conn.execute("SELECT photo_id, vector FROM look_vectors WHERE version = ?", (look_version,))
        }
    rows = conn.execute(
        "SELECT p.photo_id, COALESCE(c.joined_to, c.camera_id) AS lane, p.capture_s, p.seq_no, p.phash, "
        "MIN(f.rel_path) AS path "
        "FROM photos p JOIN cameras c USING (camera_id) "
        "JOIN files f ON f.photo_id = p.photo_id AND f.status = 'ok' "
        "GROUP BY p.photo_id"
    )
    return [
        Frame(
            r["photo_id"], r["lane"], r["capture_s"], r["seq_no"], int(r["phash"], 16), r["path"],
            vectors.get(r["photo_id"]),
        )
        for r in rows
    ]


def missing_looks(conn: sqlite3.Connection) -> int:
    """photos with a readable file but no vector from the current model."""
    return conn.execute(
        "SELECT COUNT(*) FROM photos p WHERE EXISTS (SELECT 1 FROM files f WHERE f.photo_id = p.photo_id AND "
        "f.status = 'ok') AND NOT EXISTS (SELECT 1 FROM look_vectors v WHERE v.photo_id = p.photo_id AND "
        "v.version = ?)",
        (looks.VERSION,),
    ).fetchone()[0]


def run_grouping(
    conn: sqlite3.Connection, method: str = "time+phash", settings: Settings = Settings(), activate: bool = True
) -> int:
    look_version = looks.VERSION if method == LOOK_METHOD else None
    members = group_frames(load_frames(conn, look_version), method, settings)
    lanes = camera_lanes(conn)
    own = dict(conn.execute("SELECT camera_id, clock_offset_s FROM cameras"))
    offsets = {str(cid): own[lane] for cid, lane in lanes.items()}
    if look_version is not None:
        versions = [look_version]
    else:
        versions = sorted(r[0] for r in conn.execute("SELECT DISTINCT hash_version FROM photos"))
    with conn:
        gid = conn.execute(
            "INSERT INTO grouping_runs (created_at, method, settings, hash_version, clock_offsets, lanes, "
            "app_version) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                now_iso(), method, json.dumps(asdict(settings)), ",".join(versions), json.dumps(offsets),
                json.dumps({str(cid): lane for cid, lane in lanes.items()}), __version__,
            ),
        ).lastrowid
        conn.executemany(
            "INSERT INTO auto_members (grouping_id, photo_id, group_no, pos, gap_s, bits_prev, bits_first, reason, "
            "look_prev, look_first) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (gid, m.photo_id, m.group_no, m.pos, m.gap_s, m.bits_prev, m.bits_first, m.reason, m.look_prev,
                 m.look_first)
                for m in members
            ],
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
        Member(
            r["photo_id"], r["group_no"], r["pos"], r["gap_s"], r["bits_prev"], r["bits_first"], r["reason"],
            r["look_prev"], r["look_first"],
        )
        for r in rows
    ]


def uncertain_neighbours(conn: sqlite3.Connection, grouping_id: int | None = None) -> list[tuple[str, str, str]]:
    gid = grouping_id or active_grouping(conn)
    if gid is None:
        return []
    run = conn.execute("SELECT method, settings FROM grouping_runs WHERE grouping_id = ?", (gid,)).fetchone()
    members = stored_members(conn, gid)
    calls = uncertain(members, run["method"], Settings(**json.loads(run["settings"])))
    near = anchors(load_frames(conn))
    calls += [
        (near[m.photo_id][0], m.photo_id, "placed by its file number")
        for m in members
        if m.reason == "no_time" and m.photo_id in near
    ]
    return calls


def effective_groups(conn: sqlite3.Connection, grouping_id: int | None = None) -> list[Group]:
    """automatic groups with the user's manual groups laid over them, in display order.

    a photo with no capture time sits by the photo its file number puts it next to (see anchors), else at the end.
    """
    gid = grouping_id or active_grouping(conn)
    frames = {f.photo_id: f for f in load_frames(conn)}
    auto = {}
    if gid is not None:
        auto = dict(conn.execute("SELECT photo_id, group_no FROM auto_members WHERE grouping_id = ?", (gid,)))
    manual = dict(conn.execute("SELECT photo_id, mgroup FROM manual_groups"))
    offsets = dict(conn.execute("SELECT camera_id, clock_offset_s FROM cameras"))
    near = anchors(list(frames.values()))

    def order(f: Frame) -> tuple:
        timed = frames[near[f.photo_id][0]] if f.photo_id in near else f
        t = None if timed.capture_s is None else timed.capture_s + offsets.get(f.lane, 0.0)
        return (t is None, t if t is not None else math.inf, f.lane, f.seq_no is None, f.seq_no or 0, f.path)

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
    timed = sorted(
        (g for g in groups if any(frames[p].capture_s is not None for p in g.photo_ids)),
        key=lambda g: order(frames[g.photo_ids[0]]),
    )
    index = {pid: i for i, g in enumerate(timed) for pid in g.photo_ids}

    def place(g: Group) -> tuple:
        """an undated group goes right after (or before) the group holding the photo it sits by."""
        first = g.photo_ids[0]
        if first in index:
            return (index[first], 0, 0, ())
        if first in near:
            anchor, side = near[first]
            return (index[anchor], side, frames[first].seq_no, ())
        return (len(timed), 0, 0, order(frames[first]))

    groups.sort(key=place)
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


# cameras


def camera_lanes(conn: sqlite3.Connection) -> dict[int, int]:
    """each camera's lane: the camera it was joined to, or itself."""
    return dict(conn.execute("SELECT camera_id, COALESCE(joined_to, camera_id) FROM cameras"))


def set_joins(conn: sqlite3.Connection, joins: dict[int, int | None]) -> bool:
    """say which cameras are one body: camera -> the camera it is the same as, or None for a lane of its own.

    a chain is followed to its end (a -> b and b -> c put a and b in c's lane). returns whether a lane changed;
    group again after a change.
    """
    rows = conn.execute("SELECT camera_id, joined_to, label FROM cameras").fetchall()
    current = {r["camera_id"]: r["joined_to"] for r in rows}
    label = {r["camera_id"]: r["label"] for r in rows}
    for cid, target in joins.items():
        if cid not in current or (target is not None and target not in current):
            raise ValueError(f"no camera {cid if cid not in current else target}")
        if target == cid:
            raise ValueError(f"{label[cid]} cannot be the same camera as itself")
    wanted = current | joins

    def end(cid: int) -> int:
        path = [cid]
        while wanted[cid] is not None:
            cid = wanted[cid]
            if cid in path:
                loop = [label[c] for c in path[path.index(cid):]]
                said = (
                    f"{loop[0]} and {loop[1]} are each set as the same camera as the other" if len(loop) == 2
                    else f"{', '.join(loop)} are set as the same camera as each other in a circle"
                )
                raise ValueError(f"{said}. Set one of them to —.")
            path.append(cid)
        return cid

    flat = {}
    for cid in wanted:
        lane = end(cid)
        flat[cid] = None if lane == cid else lane
    changes = [(target, cid) for cid, target in flat.items() if current[cid] != target]
    if changes:
        with conn:
            conn.executemany("UPDATE cameras SET joined_to = ? WHERE camera_id = ?", changes)
    return bool(changes)


def set_clock_offset(conn: sqlite3.Connection, camera_id: int, seconds: float) -> None:
    """a joined camera shares its lane's clock, so the fix goes to the lane."""
    with conn:
        conn.execute(
            "UPDATE cameras SET clock_offset_s = ? "
            "WHERE camera_id = (SELECT COALESCE(joined_to, camera_id) FROM cameras WHERE camera_id = ?)",
            (seconds, camera_id),
        )
