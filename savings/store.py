"""savings.db: one row per request, one per keep-warm re-read, the segments they belong to, and each thread's state.

Rows hold raw facts only — billed token counts and content sizes. Prices, the
estimator's coefficients and the compaction limits are applied when a report
is built, so a better fit or a corrected price reprices every row.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import paths

DB_PATH = paths.ROOT / "savings.db"     # under VOITTA_DESKTOP_HOME when set (tests)

ROW_FIELDS = (
    "ts", "thread", "session", "segment", "model", "speed", "geo", "priced", "kind", "moved", "ttl", "ttl_off",
    "input", "read", "w1h", "w5m", "output", "p_prev", "c_prev",
    # growth since the previous request (calibration)
    "g_out", "g_think", "g_chars", "g_pixels", "g_unknown", "calib",
    # removed by the optimizer, from messages the previous request had (old) and new ones
    "do_chars", "do_pixels", "do_unknown", "do_think", "do_think_unknown",
    "dn_chars", "dn_pixels", "dn_unknown",
    # fetched-back content: all in this request, and the part new in this request
    "f_chars", "f_pixels", "f_unknown", "f_out", "f_think", "f_rounds",
    "fn_chars", "fn_pixels", "fn_unknown", "fn_out", "fn_think", "fn_rounds",
    "fn_calls", "fetch_only", "fetch_out", "fetch_model", "fetch_speed",
    "attrib", "mismatch",
    # bridged requests: estimated tokens of the system prompt and tools
    "ctx_tokens",
)
REREAD_FIELDS = ("ts", "thread", "session", "model", "speed", "geo", "input", "read", "w1h", "w5m", "output")
_TEXT = {"thread", "session", "segment", "model", "speed", "geo", "kind", "fetch_model", "fetch_speed",
         "attrib", "mismatch"}


def _column_type(f: str) -> str:
    retval = "TEXT" if f in _TEXT else "REAL" if f == "ts" else "INTEGER"
    return retval


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rows (
    id INTEGER PRIMARY KEY,
    {", ".join(f"{f} {_column_type(f)}" for f in ROW_FIELDS)}
);
CREATE INDEX IF NOT EXISTS rows_segment ON rows(segment, id);
CREATE INDEX IF NOT EXISTS rows_ts ON rows(ts);
CREATE TABLE IF NOT EXISTS rereads (
    id INTEGER PRIMARY KEY,
    {", ".join(f"{f} {_column_type(f)}" for f in REREAD_FIELDS)}
);
CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    thread TEXT, session TEXT, model TEXT,
    started REAL,
    max_p INTEGER DEFAULT 0,
    closed TEXT,                   -- NULL while open; else 'compaction', 'rewrite' or 'gap'
    unmeasured TEXT                -- why the segment can't be measured, or NULL
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    state TEXT
);
"""


class Store:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            # A savings.db made by an earlier version lacks the fields added since;
            # its rows get NULL there.
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(rows)")}
            for f in ROW_FIELDS:
                if f not in have:
                    self._db.execute(f"ALTER TABLE rows ADD COLUMN {f} {_column_type(f)}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ── write path ──────────────────────────────────────────────────────

    def commit_request(self, row: dict, thread_id: str, state: dict, segment: dict,
                       closed: tuple[str, str] | None = None) -> int:
        """Store one request atomically: its row, its segment, the thread's new state.

        ``closed`` is (segment id, 'compaction' | 'rewrite') when this request
        ended the thread's previous segment.
        """
        cols = ", ".join(ROW_FIELDS)
        marks = ", ".join("?" for _ in ROW_FIELDS)
        values = [json.dumps(row[f]) if f == "attrib" else row[f] for f in ROW_FIELDS]
        with self._lock:
            self._db.execute("BEGIN")
            try:
                if closed:
                    self._db.execute("UPDATE segments SET closed = ? WHERE id = ?", (closed[1], closed[0]))
                self._db.execute(
                    "INSERT INTO segments (id, thread, session, model, started, max_p, closed, unmeasured) "
                    "VALUES (:id, :thread, :session, :model, :started, :max_p, NULL, :unmeasured) "
                    "ON CONFLICT(id) DO UPDATE SET max_p = MAX(max_p, excluded.max_p), "
                    "model = excluded.model, unmeasured = COALESCE(segments.unmeasured, excluded.unmeasured)",
                    segment)
                cur = self._db.execute(f"INSERT INTO rows ({cols}) VALUES ({marks})", values)
                self._db.execute("INSERT INTO threads (id, state) VALUES (?, ?) "
                                 "ON CONFLICT(id) DO UPDATE SET state = excluded.state",
                                 (thread_id, json.dumps(state)))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return cur.lastrowid

    def commit_reread(self, reread: dict, thread_id: str, state: dict | None) -> None:
        """Store one keep-warm re-read, and the thread's state if it has one, atomically."""
        cols = ", ".join(REREAD_FIELDS)
        marks = ", ".join("?" for _ in REREAD_FIELDS)
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute(f"INSERT INTO rereads ({cols}) VALUES ({marks})",
                                 [reread[f] for f in REREAD_FIELDS])
                if state is not None:
                    self._db.execute("UPDATE threads SET state = ? WHERE id = ?", (json.dumps(state), thread_id))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def thread_state(self, thread_id: str) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT state FROM threads WHERE id = ?", (thread_id,)).fetchone()
        return json.loads(r["state"]) if r else None

    # ── read path ───────────────────────────────────────────────────────

    def last_row_id(self) -> int:
        with self._lock:
            r = self._db.execute("SELECT MAX(id) AS m FROM rows").fetchone()
        return r["m"] or 0

    def last_reread_id(self) -> int:
        with self._lock:
            r = self._db.execute("SELECT MAX(id) AS m FROM rereads").fetchone()
        retval = r["m"] or 0
        return retval

    def all_rereads(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM rereads ORDER BY id").fetchall()
        retval = [dict(r) for r in rows]
        return retval

    def all_rows(self, since: float = 0.0) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM rows WHERE ts >= ? ORDER BY id", (since,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["attrib"] = json.loads(d["attrib"]) if d["attrib"] else {}
            out.append(d)
        return out

    def segments(self) -> dict[str, dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM segments").fetchall()
        return {r["id"]: dict(r) for r in rows}
