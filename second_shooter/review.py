"""keep marks and the one undo history for split, merge, keep and unkeep; it stays in the project, so undo and redo
work after reopening.

each edit row holds the state it changed, before and after: per photo its manual group (null: none), or whether it
is kept. an undo puts back the newest live edit's before and adds an 'undo' row, which the edit's undone_by names. a
redo puts that edit's after back as a new row of the same kind, which the undo row's undone_by names. a new edit,
not a redo, ends what can be redone. camera, clock and grouping-method changes are not in the history.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from .project import now_iso

GROUP_KINDS = ("split", "merge")
KEEP_KINDS = ("keep", "unkeep")


@dataclass
class Change:
    kind: str  # the kind of the edit undone or redone
    photo_ids: list[str]
    groups: bool  # the groups changed, not only keep marks
    kept: dict[str, bool]  # keep marks after the change


def kept(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT photo_id FROM keeps")}


def _apply(conn: sqlite3.Connection, kind: str, state: dict) -> None:
    """put the state of an edit's photos in place; the caller holds the transaction."""
    if kind in GROUP_KINDS:
        for pid, mgroup in state.items():
            if mgroup is None:
                conn.execute("DELETE FROM manual_groups WHERE photo_id = ?", (pid,))
            else:
                conn.execute("INSERT OR REPLACE INTO manual_groups (photo_id, mgroup) VALUES (?, ?)", (pid, mgroup))
    elif kind in KEEP_KINDS:
        for pid, keep in state.items():
            if keep:
                conn.execute("INSERT OR IGNORE INTO keeps (photo_id, at) VALUES (?, ?)", (pid, now_iso()))
            else:
                conn.execute("DELETE FROM keeps WHERE photo_id = ?", (pid,))
    else:
        raise ValueError(f"not an edit: {kind}")


def _insert(conn: sqlite3.Connection, kind: str, before: dict, after: dict) -> int:
    return conn.execute(
        "INSERT INTO group_edits (at, kind, before, after) VALUES (?, ?, ?, ?)",
        (now_iso(), kind, json.dumps(before), json.dumps(after)),
    ).lastrowid


def set_kept(conn: sqlite3.Connection, photo_id: str, keep: bool) -> bool:
    """mark or unmark one picture; False when it already was so (nothing is recorded)."""
    if conn.execute("SELECT 1 FROM photos WHERE photo_id = ?", (photo_id,)).fetchone() is None:
        raise KeyError(f"no photo {photo_id}")
    now = conn.execute("SELECT 1 FROM keeps WHERE photo_id = ?", (photo_id,)).fetchone() is not None
    if now == keep:
        return False
    with conn:
        _apply(conn, "keep", {photo_id: keep})
        _insert(conn, "keep" if keep else "unkeep", {photo_id: now}, {photo_id: keep})
    return True


def next_undo(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """the newest edit, first-made or redone, that is not undone."""
    return conn.execute(
        "SELECT * FROM group_edits WHERE kind != 'undo' AND undone_by IS NULL ORDER BY edit_id DESC LIMIT 1"
    ).fetchone()


def next_redo(conn: sqlite3.Connection) -> tuple[sqlite3.Row, sqlite3.Row] | None:
    """the newest undo since the last new edit that is not redone yet, with the edit it undid."""
    last_new = conn.execute(
        "SELECT MAX(edit_id) FROM group_edits e WHERE kind != 'undo' AND NOT EXISTS "
        "(SELECT 1 FROM group_edits u WHERE u.kind = 'undo' AND u.undone_by = e.edit_id)"
    ).fetchone()[0]
    undo_row = conn.execute(
        "SELECT * FROM group_edits WHERE kind = 'undo' AND undone_by IS NULL AND edit_id > ? "
        "ORDER BY edit_id DESC LIMIT 1",
        (last_new or 0,),
    ).fetchone()
    if undo_row is None:
        return None
    edit = conn.execute("SELECT * FROM group_edits WHERE undone_by = ?", (undo_row["edit_id"],)).fetchone()
    return undo_row, edit


def _change(conn: sqlite3.Connection, kind: str, state: dict) -> Change:
    marks = kept(conn)
    pids = list(state)
    return Change(kind, pids, kind in GROUP_KINDS, {p: p in marks for p in pids} if kind in KEEP_KINDS else {})


def undo(conn: sqlite3.Connection) -> Change | None:
    edit = next_undo(conn)
    if edit is None:
        return None
    before, after = json.loads(edit["before"]), json.loads(edit["after"])
    with conn:
        _apply(conn, edit["kind"], before)
        undo_id = _insert(conn, "undo", after, before)
        conn.execute("UPDATE group_edits SET undone_by = ? WHERE edit_id = ?", (undo_id, edit["edit_id"]))
    return _change(conn, edit["kind"], before)


def redo(conn: sqlite3.Connection) -> Change | None:
    found = next_redo(conn)
    if found is None:
        return None
    undo_row, edit = found
    before, after = json.loads(edit["before"]), json.loads(edit["after"])
    with conn:
        _apply(conn, edit["kind"], after)
        redo_id = _insert(conn, edit["kind"], before, after)
        conn.execute("UPDATE group_edits SET undone_by = ? WHERE edit_id = ?", (redo_id, undo_row["edit_id"]))
    return _change(conn, edit["kind"], after)
