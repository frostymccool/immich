"""How often browser uploads were refused or got stuck, by kind and hour, for the nightly routines review.

Only fixed code words are kept (an UploadError's kind), never a person, address, path or message. In its own small
SQLite file, because counts in memory and the container's log are both gone after every update. Counting must never get
in the way of an upload: any trouble with the file is logged once and otherwise ignored."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)

KEEP_S = 60 * 86400
_KIND = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")


class UploadProblems:
    def __init__(self, path: str, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._warned = False
        try:
            self._db = sqlite3.connect(path, check_same_thread=False, timeout=5)
            with self._db:
                self._db.execute("CREATE TABLE IF NOT EXISTS problems (hour INTEGER, kind TEXT, n INTEGER, PRIMARY KEY (hour, kind))")
        except sqlite3.Error as ex:
            self._trouble(ex)
            self._db = None

    def _trouble(self, ex: Exception) -> None:
        if not self._warned:
            log.warning("upload problems are not being counted: %s", ex)
            self._warned = True

    def note(self, kind: str) -> None:
        if self._db is None or not _KIND.match(kind or ""):
            return
        hour = int(self._clock() // 3600) * 3600
        try:
            with self._lock, self._db:
                self._db.execute("INSERT INTO problems VALUES (?, ?, 1) ON CONFLICT (hour, kind) DO UPDATE SET n = n + 1", (hour, kind))
                self._db.execute("DELETE FROM problems WHERE hour < ?", (hour - KEEP_S,))
        except sqlite3.Error as ex:
            self._trouble(ex)

    def counts(self, since: float, until: float) -> list[tuple[str, int]]:
        """[("upload:<kind>", how many)] for the hours starting in [since, until), most frequent first."""
        if self._db is None:
            return []
        try:
            with self._lock:
                rows = self._db.execute("SELECT kind, SUM(n) FROM problems WHERE hour >= ? AND hour < ? GROUP BY kind "
                                        "ORDER BY 2 DESC, 1", (since, until)).fetchall()
        except sqlite3.Error as ex:
            self._trouble(ex)
            return []
        return [("upload:" + k, int(n)) for k, n in rows]
