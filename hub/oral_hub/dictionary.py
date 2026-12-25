"""Offline ECDICT lookups (read-only ``ecdict.db``, built by hub/scripts/import_ecdict.py)."""

from __future__ import annotations

import csv
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from oral_hub.db import connect

COLUMNS = ("word", "phonetic", "definition", "translation", "pos", "collins", "oxford", "tag", "bnc", "frq",
           "exchange", "detail", "audio")
EXCHANGE_NAMES = {"p": "past", "d": "past_participle", "i": "present_participle", "3": "third_person",
                  "r": "comparative", "t": "superlative", "s": "plural", "0": "lemma", "1": "lemma_of"}
_SW_RE = re.compile(r"[^a-z0-9]")


def strip_word(word: str) -> str:
    return _SW_RE.sub("", word.lower())


class Dictionary:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()

    @property
    def available(self) -> bool:
        return self.path.is_file()

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = connect(self.path, readonly=True)
            self._local.conn = c
        return c

    def _row(self, sql: str, arg: str) -> sqlite3.Row | None:
        return self._conn().execute(sql, (arg,)).fetchone()

    def lookup(self, word: str) -> dict[str, Any] | None:
        w = (word or "").strip()[:64]
        if not w or not self.available:
            return None
        row = self._row("SELECT * FROM stardict WHERE word=? COLLATE NOCASE", w)
        if row is None:
            cleaned = w.strip(" .,!?;:\"'“”‘’()[]")
            if cleaned != w and cleaned:
                row = self._row("SELECT * FROM stardict WHERE word=? COLLATE NOCASE", cleaned)
        if row is None and strip_word(w):
            row = self._row("SELECT * FROM stardict WHERE sw=? ORDER BY (frq IS NULL OR frq=0), frq LIMIT 1", strip_word(w))
        if row is None:
            return None
        lemma = row["word"]
        forms = parse_exchange(row["exchange"])
        if forms.get("lemma") and forms.get("lemma") != row["word"]:
            base = self._row("SELECT * FROM stardict WHERE word=? COLLATE NOCASE", forms["lemma"])
            if base is not None and (not row["translation"] or len(row["translation"]) < 8):
                row, lemma = base, base["word"]
                forms = parse_exchange(row["exchange"])
            else:
                lemma = forms["lemma"]
        forms.pop("lemma", None)
        forms.pop("lemma_of", None)
        ipa = (row["phonetic"] or "").strip()
        return {
            "word": row["word"], "lemma": lemma, "ipa": f"/{ipa}/" if ipa else None,
            "pos": _pos_list(row["translation"]),
            "zh": _lines(row["translation"]), "en": _lines(row["definition"]),
            "tags": (row["tag"] or "").split(), "collins": row["collins"] or 0, "oxford": bool(row["oxford"]),
            "frq": row["frq"] or None, "cefr": None, "forms": forms,
        }


def _lines(text: str | None) -> list[str]:
    return [x.strip() for x in (text or "").replace("\\n", "\n").split("\n") if x.strip()][:8]


def _pos_list(translation: str | None) -> list[str]:
    out = []
    for line in _lines(translation):
        m = re.match(r"^([a-z]+\.)", line)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def parse_exchange(text: str | None) -> dict[str, str]:
    out = {}
    for part in (text or "").split("/"):
        if ":" in part:
            k, v = part.split(":", 1)
            if k in EXCHANGE_NAMES and v:
                out[EXCHANGE_NAMES[k]] = v
    return out


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


def import_csv(csv_path: Path, db_path: Path, *, batch: int = 20000) -> int:
    """(Re)build ``ecdict.db`` atomically from ECDICT's ``ecdict.csv``. Returns the row count."""
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(str(tmp))
    conn.executescript(
        "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
        "CREATE TABLE stardict (word TEXT NOT NULL PRIMARY KEY COLLATE NOCASE, sw TEXT NOT NULL, phonetic TEXT, "
        "definition TEXT, translation TEXT, pos TEXT, collins INTEGER, oxford INTEGER, tag TEXT, bnc INTEGER, "
        "frq INTEGER, exchange TEXT, detail TEXT, audio TEXT);"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
    )
    n = 0
    rows: list[tuple[Any, ...]] = []
    with open(csv_path, newline="", encoding="utf-8") as fh:
        reader: Iterable[dict[str, str]] = csv.DictReader(fh)
        for rec in reader:
            word = (rec.get("word") or "").strip()
            if not word:
                continue
            rows.append((word, strip_word(word), rec.get("phonetic"), rec.get("definition"), rec.get("translation"),
                         rec.get("pos"), _int(rec.get("collins")), _int(rec.get("oxford")), rec.get("tag"),
                         _int(rec.get("bnc")), _int(rec.get("frq")), rec.get("exchange"), rec.get("detail"),
                         rec.get("audio")))
            if len(rows) >= batch:
                n += _flush(conn, rows)
        n += _flush(conn, rows)
    conn.execute("CREATE INDEX stardict_sw ON stardict(sw)")
    conn.executemany("INSERT INTO meta VALUES (?,?)", [
        ("source", "ECDICT (https://github.com/skywind3000/ECDICT, MIT)"), ("rows", str(n)),
        ("imported_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))])
    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    tmp.replace(db_path)
    return n


def _flush(conn: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    conn.executemany("INSERT OR IGNORE INTO stardict VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    k = len(rows)
    rows.clear()
    return k
