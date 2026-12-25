"""Owner passphrase: env hash (wins) or DB hash, plus the first-run setup code.

* ``ORAL_HUB_PASSWORD_HASH`` (argon2id) in the EnvironmentFile always wins; the command-line
  script ``hub/scripts/hash_password.py`` stays as the fallback way to set it.
* Otherwise the hash set through ``/setup`` (or "修改口令") lives in ``kv.password_hash``.
* With neither, the hub is in *setup mode*: only ``/setup`` and ``/healthz`` work. A one-time
  setup code (192-bit, 24 h) is written to ``<data>/setup_code.txt`` (0600) for the person who
  deployed the hub to hand to the owner; the DB keeps only its sha256. The code is never
  logged or printed. The plaintext passphrase never leaves the owner's browser → hub request.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from oral_hub.db import Database
from oral_hub.util import iso, now_iso, sha256_hex

log = logging.getLogger("oral_hub.passwords")
SETUP_CODE_TTL_S = 24 * 3600
MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 256
_KV_HASH = "password_hash"
_KV_CODE = "setup_code_hash"
_KV_CODE_EXP = "setup_code_expires_ts"


class PasswordError(ValueError):
    pass


def check_new_password(password: object, repeat: object) -> str:
    if not isinstance(password, str) or not isinstance(repeat, str):
        raise PasswordError("请输入两遍新口令")
    if password != repeat:
        raise PasswordError("两次输入的口令不一致")
    if len(password) < MIN_PASSWORD_LEN:
        raise PasswordError(f"口令至少 {MIN_PASSWORD_LEN} 个字符")
    if len(password) > MAX_PASSWORD_LEN:
        raise PasswordError(f"口令最多 {MAX_PASSWORD_LEN} 个字符")
    return password


class PasswordStore:
    def __init__(self, env_hash: str, db: Database, code_path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._env = env_hash if env_hash.startswith("$argon2id$") else ""
        self.db = db
        self.code_path = code_path
        self.clock = clock
        self._ph = PasswordHasher()
        self._sem = threading.BoundedSemaphore(1)
        self._lock = threading.Lock()
        self._db_hash = db.kv_get(_KV_HASH)

    # ------------------------------------------------------------------ state
    @property
    def source(self) -> str | None:
        if self._env:
            return "env"
        return "db" if self._db_hash else None

    @property
    def setup_required(self) -> bool:
        return self.source is None

    @property
    def configured(self) -> bool:
        return not self.setup_required

    def _hash(self) -> str:
        return self._env or self._db_hash or ""

    # ----------------------------------------------------------------- verify
    def verify(self, candidate: str) -> bool:
        h = self._hash()
        if not h or not isinstance(candidate, str) or not (1 <= len(candidate) <= MAX_PASSWORD_LEN):
            return False
        with self._sem:  # one argon2 at a time on the slow server
            try:
                return bool(self._ph.verify(h, candidate))
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                return False

    def set_password(self, password: str, *, keep: str = "") -> int:
        """Store a new argon2id hash in the DB (not allowed while the env hash is in charge)."""
        if self._env:
            raise PasswordError("口令由服务器配置文件管理")
        new_hash = self._ph.hash(password)
        with self.db.tx() as c:
            revoked = c.execute("DELETE FROM auth_sessions WHERE id_hash != ?", (sha256_hex(keep),)).rowcount
            self.db.kv_set(_KV_HASH, new_hash, c)
            self.db.kv_set("password_set_at", now_iso(), c)
            c.execute("DELETE FROM kv WHERE key IN (?, ?)", (_KV_CODE, _KV_CODE_EXP))
        with self._lock:
            self._db_hash = new_hash
        self._remove_code_file()
        return revoked

    # ------------------------------------------------------------- setup code
    def code_expires_ts(self) -> float | None:
        v = self.db.kv_get(_KV_CODE_EXP)
        return float(v) if v else None

    def ensure_setup_code(self) -> bool:
        """In setup mode, make sure a valid code exists (new one if missing/expired). True if (re)issued."""
        if not self.setup_required:
            self._remove_code_file()
            return False
        exp = self.code_expires_ts()
        if self.db.kv_get(_KV_CODE) and exp and exp > self.clock() and self.code_path.is_file():
            return False
        code = secrets.token_urlsafe(24)  # 192 bits
        exp = self.clock() + SETUP_CODE_TTL_S
        self.code_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.code_path.with_name(self.code_path.name + ".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{code}\n# oral-hub 一次性设置码，有效期到 {iso(exp)}（UTC）。把第一行交给使用者，"
                     f"在 /setup 页面填写；用过即作废。\n")
        os.chmod(tmp, 0o600)
        with self.db.tx() as c:
            self.db.kv_set(_KV_CODE, sha256_hex(code), c)
            self.db.kv_set(_KV_CODE_EXP, str(exp), c)
        os.replace(tmp, self.code_path)
        log.warning("oral-hub 还没有设置口令：一次性设置码已写入 %s（600 权限，24 小时有效）", self.code_path)
        return True

    def check_setup_code(self, code: object) -> str:
        """``ok`` | ``bad`` | ``expired``."""
        stored, exp = self.db.kv_get(_KV_CODE), self.code_expires_ts()
        if not isinstance(code, str) or not stored or not (8 <= len(code.strip()) <= 128):
            return "bad"
        if not hmac.compare_digest(sha256_hex(code.strip()), stored):
            return "bad"
        if not exp or exp <= self.clock():
            return "expired"
        return "ok"

    def _remove_code_file(self) -> None:
        try:
            self.code_path.unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove the setup code file")
