"""The nightly review: what went wrong in the last day, grouped by kind, and whether plain code already handles it.

Once a night (about 01:00 US Pacific) the bridge counts the last day's failures, refusals and things left waiting for
a person, from its own records. It calls no language model and starts nothing: it only keeps a list, in
`/data/routines.db`, of every kind seen:

- **open**: seen, and nothing in the code recovers from it yet. Building that is work for a later release.
- **built**: the code now recovers from it (a tested routine). If it is seen again after that, it is opened again.
- **skip**: not worth a routine, with the reason.

A kind is a fixed code word such as `import:timeout`: never a file name, a person's name or a message. The count of
open and built kinds is published retained on `<root>/routines`.

    python -m bridge.routines list                     the list (in the container)
    python -m bridge.routines mark <kind> built|skip|open "<reason>"
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

REVIEW_ZONE = ZoneInfo("America/Los_Angeles")
REVIEW_HOUR = 1
DAY_S = 24 * 3600
STATUSES = ("open", "built", "skip")
Source = Callable[[float, float], list[tuple[str, int]]]

# Decided in advance, used the first time a kind is seen. Only "skip" belongs here: a kind the code handles should not
# be seen at all, and a later decision is made with `mark`.
DECIDED: dict[str, tuple[str, str]] = {
    "log:bridge.pressure:warning": ("skip", "the back-off is the routine: it pauses imports and resumes by itself"),
    "autofix:no_place": ("skip", "no picture of the owner's proves a place; looked at again every 6 hours"),
    "autofix:file_moved": ("skip", "the file left the folder after its import; nothing to correct it from"),
}


def import_kind(error: str) -> str:
    """A failed import's stored error as a code word."""
    e = (error or "").lower()
    for word, kind in (("api key", "api_key"), ("permission", "api_key"), ("http 5", "immich_5xx"), ("http 4", "immich_4xx"),
                       ("timed out", "timeout"), ("timeout", "timeout"), ("connection", "unreachable"), ("unsupported", "unsupported"),
                       ("no such file", "file_gone"), ("no longer", "file_gone")):
        if word in e:
            return "import:" + kind
    return "import:other"


def autofix_kind(reason: str) -> str:
    """Why a file is still waiting for its place or time, as a code word."""
    r = (reason or "").lower()
    if r.startswith("could not be checked"):
        return "autofix:check_failed"
    if "no longer in the folder" in r:
        return "autofix:file_moved"
    if "time zone" in r and ("not known" in r or "set by hand" in r):
        return "autofix:zone_unknown"
    if "no capture time" in r or "clock was never set" in r or "in the future" in r or "existed" in r:
        return "autofix:no_date"
    return "autofix:no_place"


def tally(kinds) -> list[tuple[str, int]]:
    out: dict[str, int] = {}
    for k in kinds:
        out[k] = out.get(k, 0) + 1
    return sorted(out.items())


def log_source(ring) -> Source:
    """Warnings and errors still in the log buffer (it is emptied by a restart, so a deploy day is undercounted)."""
    def counts(since: float, until: float) -> list[tuple[str, int]]:
        return tally(f"log:{e['logger']}:{e['level'].lower()}" for e in ring.entries("WARNING", limit=0) if since <= e["ts"] < until)
    return counts


def next_review(now: float) -> float:
    """The next 01:00 Pacific after `now` (unix seconds)."""
    t = datetime.fromtimestamp(now, REVIEW_ZONE)
    at = t.replace(hour=REVIEW_HOUR, minute=0, second=0, microsecond=0)
    if at <= t:
        at = (at + timedelta(days=1)).replace(hour=REVIEW_HOUR)  # wall-clock 01:00, also across a clock change
    return at.timestamp()


class Routines:
    def __init__(self, db_path: str):
        self._lock = threading.Lock()
        self._sources: dict[str, Source] = {}
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS kinds (kind TEXT PRIMARY KEY, status TEXT, reason TEXT, first_seen REAL,
            last_seen REAL, last_count INTEGER, total INTEGER, decided_at REAL, reopened INTEGER DEFAULT 0)""")
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def add_source(self, name: str, source: Source | None) -> None:
        """A part of the bridge that can say what went wrong: `source(since, until)` -> [(kind, count)]."""
        if source is not None:
            self._sources[name] = source

    @property
    def reviewed_at(self) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key='reviewed_at'").fetchone()
        return float(row[0]) if row else None

    def review(self, now: float | None = None) -> dict:
        """Counts the time since the last review (a day the first time, two days at most) and updates the list."""
        now = time.time() if now is None else now
        last = self.reviewed_at
        since = max(last if last else now - DAY_S, now - 2 * DAY_S)
        seen: dict[str, int] = {}
        for name, source in self._sources.items():
            try:
                for kind, n in source(since, now):
                    if n > 0:
                        seen[str(kind)] = seen.get(str(kind), 0) + int(n)
            except Exception as ex:  # noqa: BLE001 - one part that cannot answer must not stop the review
                log.warning("nightly review: %s could not be counted: %s", name, ex)
                seen["review:source_failed"] = seen.get("review:source_failed", 0) + 1
        with self._lock:
            for kind, n in seen.items():
                row = self._db.execute("SELECT status FROM kinds WHERE kind=?", (kind,)).fetchone()
                if row is None:
                    status, reason = DECIDED.get(kind, ("open", ""))
                    self._db.execute("INSERT INTO kinds VALUES (?,?,?,?,?,?,?,?,0)", (kind, status, reason, now, now, n, n,
                                                                                    now if status != "open" else None))
                elif row[0] == "built":  # the routine did not hold: opened again
                    self._db.execute("UPDATE kinds SET status='open', reopened=reopened+1, last_seen=?, last_count=?, total=total+? "
                                     "WHERE kind=?", (now, n, n, kind))
                else:
                    self._db.execute("UPDATE kinds SET last_seen=?, last_count=?, total=total+? WHERE kind=?", (now, n, n, kind))
            self._db.execute("INSERT OR REPLACE INTO meta VALUES ('reviewed_at', ?)", (str(now),))
            self._db.commit()
        out = self.counts()
        log.info("nightly review: %d kind(s) seen since the last one; %d open, %d built", len(seen), out["open"], out["built"])
        return out

    def mark(self, kind: str, status: str, reason: str = "") -> None:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        if status == "skip" and not reason.strip():
            raise ValueError("a kind that is not worth a routine needs the reason")
        with self._lock:
            if self._db.execute("UPDATE kinds SET status=?, reason=?, decided_at=? WHERE kind=?",
                                (status, reason.strip(), time.time(), kind)).rowcount == 0:
                raise ValueError(f"{kind} is not on the list")
            self._db.commit()

    def counts(self) -> dict:
        with self._lock:
            c = dict(self._db.execute("SELECT status, count(*) FROM kinds GROUP BY status").fetchall())
        return {"open": c.get("open", 0), "built": c.get("built", 0), "skip": c.get("skip", 0), "reviewed_at": self.reviewed_at}

    def items(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT kind,status,reason,first_seen,last_seen,last_count,total,reopened FROM kinds "
                                    "ORDER BY status='open' DESC, last_seen DESC, kind").fetchall()
        return [dict(zip(("kind", "status", "reason", "first_seen", "last_seen", "last_count", "total", "reopened"), r)) for r in rows]

    def payload(self, local_time: Callable[[float | None], str]) -> dict | None:
        """What `<root>/routines` carries: counts only. None until the first review."""
        c = self.counts()
        if c["reviewed_at"] is None:
            return None
        return {"open": c["open"], "built": c["built"], "reviewed_at": local_time(c["reviewed_at"])}

    def run(self, stop: threading.Event, on_done: Callable[[], None] | None = None) -> None:
        """Reviews once shortly after the very first start, then every night at 01:00 Pacific."""
        wait = 60.0 if self.reviewed_at is None else max(1.0, next_review(time.time()) - time.time())
        while not stop.wait(wait):
            try:
                self.review()
                if on_done:
                    on_done()
            except Exception:
                log.exception("nightly review failed")
            wait = max(60.0, next_review(time.time()) - time.time())


def main(argv: list[str]) -> int:
    path = os.path.join(os.environ.get("DATA_DIR") or os.path.dirname(os.environ.get("STATE_DB", "/data/state.db")), "routines.db")
    if not os.path.exists(path):
        print(f"no list yet ({path})")
        return 1
    r = Routines(path)
    try:
        if argv[:1] == ["mark"] and len(argv) >= 3:
            r.mark(argv[1], argv[2], " ".join(argv[3:]))
        elif argv not in ([], ["list"]):
            print(__doc__)
            return 2
        day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t)) if t else "-"  # noqa: E731
        for i in r.items():
            print(f"{i['status']:<5} {i['kind']:<40} last {day(i['last_seen'])} x{i['last_count']:<5} total {i['total']:<6}"
                  f"{' reopened x' + str(i['reopened']) if i['reopened'] else ''} {i['reason'] or ''}")
        print(json.dumps(r.counts()))
    except ValueError as ex:
        print(ex)
        return 2
    finally:
        r.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
