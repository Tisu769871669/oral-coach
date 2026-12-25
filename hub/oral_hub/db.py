"""SQLite access: one connection per thread, serialized ``BEGIN IMMEDIATE`` write transactions."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from importlib import resources
from pathlib import Path
from typing import Any, Iterator

from oral_hub.util import now_iso

SCHEMA_VERSION = 2  # 1: v4.0 (2016566) · 2: session_items (review sentence → error card)


def _schema_sql() -> str:
    return resources.files("oral_hub").joinpath("schema.sql").read_text(encoding="utf-8")


def connect(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only=ON")
    else:
        conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def _set_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute("INSERT INTO kv(key, value, updated_at) VALUES ('schema_version', ?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (str(version), now_iso()))


def _backfill_session_items(conn: sqlite3.Connection) -> int:
    """v1 → v2: map every finalized review sentence to its (live) error card by ``dedupe_key``.

    Same rule as ingest: a sentence whose ``natural`` differs from ``original`` became the card
    ``e:<normalized natural>``. Cards the owner deleted are not mapped. Idempotent.
    """
    from oral_hub.srs import error_key, normalize_sentence  # srs imports util only; avoid a cycle at import

    n = 0
    now_s = now_iso()
    for srow in conn.execute("SELECT id, review_json FROM sessions WHERE review_json IS NOT NULL").fetchall():
        try:
            review = json.loads(srow["review_json"])
        except ValueError:
            continue
        sentences = review.get("sentences") if isinstance(review, dict) else None
        for sent in sentences if isinstance(sentences, list) else []:
            if not isinstance(sent, dict) or not isinstance(sent.get("id"), str):
                continue
            natural, original = (sent.get("natural") or "").strip(), (sent.get("original") or "").strip()
            if not natural or normalize_sentence(natural) == normalize_sentence(original):
                continue
            item = conn.execute("SELECT id FROM srs_items WHERE dedupe_key=? AND deleted_at IS NULL",
                                (error_key(natural),)).fetchone()
            if item is None:
                continue
            cur = conn.execute("INSERT OR IGNORE INTO session_items(session_id, sentence_id, item_id, created_at) "
                               "VALUES (?,?,?,?)", (srow["id"], sent["id"], item["id"], now_s))
            n += cur.rowcount
    return n


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()

    # ------------------------------------------------------------------ setup
    def migrate(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.conn()
        with self._write_lock:
            conn.executescript(_schema_sql())
            # schema.sql only has CREATE ... IF NOT EXISTS, so new tables / indexes already exist here;
            # the steps below fill them (and would hold ALTER TABLE ... ADD COLUMN for new columns).
            row = conn.execute("SELECT value FROM kv WHERE key='schema_version'").fetchone()
            version = int(row["value"]) if row is not None else SCHEMA_VERSION  # brand-new database
            if version < 2:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _backfill_session_items(conn)
                    _set_version(conn, 2)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                version = 2
            if row is None:
                _set_version(conn, SCHEMA_VERSION)

    @property
    def schema_version(self) -> int:
        return int(self.kv_get("schema_version", "0") or 0)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = connect(self.path)
            self._local.conn = c
            with self._all_lock:
                self._all.append(c)
        return c

    def close_thread(self) -> None:
        """Release the connection owned by a short-lived worker, if it opened one."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        del self._local.conn
        with self._all_lock:
            if conn in self._all:
                self._all.remove(conn)
                conn.close()

    def close(self) -> None:
        with self._all_lock:
            for c in self._all:
                with contextlib.suppress(Exception):
                    c.close()
            self._all.clear()
        self._local = threading.local()

    # ------------------------------------------------------------------ access
    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` ... ``COMMIT`` (rollback on any exception)."""
        conn = self.conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def one(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, params).fetchone()

    def all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return self.conn().execute(sql, params).fetchall()

    def scalar(self, sql: str, params: Any = (), default: Any = None) -> Any:
        row = self.conn().execute(sql, params).fetchone()
        return default if row is None or row[0] is None else row[0]

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return default if row is None else row["value"]

    def kv_set(self, key: str, value: str, conn: sqlite3.Connection | None = None) -> None:
        sql = ("INSERT INTO kv(key, value, updated_at) VALUES (?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at")
        if conn is not None:
            conn.execute(sql, (key, value, now_iso()))
        else:
            with self.tx() as c:
                c.execute(sql, (key, value, now_iso()))
