"""Receipts of browser uploads, per person: the record of what reached copyparty, kept by the bridge.

Same columns as the phone app's `copyparty_upload_receipts` (copyparty_receipt.repository.dart), plus the bridge user
and a device label. A receipt is written by the BRIDGE when copyparty confirms the file complete (the handshake needs
nothing and every chunk id matched), never on the page's word. The page only adds what it alone knows: that it
re-read the original and it matched (source_checked), and that it deleted it (source_deleted).

Browser receipts have no whole-file sha512 or SHA-1 (WebCrypto cannot hash a multi-GB file incrementally): the chunk
id list IS the content check (each id = sha512 of its chunk, truncated to 33 bytes).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT NOT NULL,
  filename TEXT NOT NULL,
  local_path TEXT NOT NULL DEFAULT '',
  device TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL,
  sha512_file TEXT,
  wark TEXT NOT NULL,
  upload_timestamp INTEGER NOT NULL,
  copyparty_url TEXT NOT NULL,
  source_deleted INTEGER NOT NULL DEFAULT 0,
  upload_confirmed INTEGER NOT NULL DEFAULT 1,
  immich_asset_id TEXT,
  chunk_hashes TEXT NOT NULL,
  chunk_size INTEGER NOT NULL,
  sha1_b64 TEXT,
  source_mtime_ms INTEGER,
  source_checked INTEGER NOT NULL DEFAULT 0,
  UNIQUE (uid, copyparty_url, wark)
);
CREATE INDEX IF NOT EXISTS receipts_pending ON receipts (uid, upload_confirmed, source_deleted);
"""

PUBLIC = ("id", "filename", "local_path", "device", "size_bytes", "wark", "upload_timestamp", "copyparty_url",
          "source_deleted", "upload_confirmed", "chunk_size", "source_mtime_ms", "source_checked")


class Receipts:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.commit()

    def confirmed(self, uid: str, vpath: str, name: str, size: int, wark: str, chunk_ids: list[str], chunk_size: int,
                  local_path: str = "", device: str = "", mtime_ms: int | None = None) -> int:
        """Records a file copyparty has just confirmed complete. Idempotent per (person, path, content)."""
        with self._lock:
            self._db.execute(
                """INSERT INTO receipts (uid, filename, local_path, device, size_bytes, wark, upload_timestamp, copyparty_url,
                   chunk_hashes, chunk_size, source_mtime_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (uid, copyparty_url, wark) DO UPDATE SET local_path=excluded.local_path,
                   device=excluded.device, source_mtime_ms=excluded.source_mtime_ms""",
                (uid, name, local_path[:1024], device[:80], size, wark, int(time.time() * 1000), vpath,
                 json.dumps(chunk_ids), chunk_size, mtime_ms))
            self._db.commit()
            row = self._db.execute("SELECT id FROM receipts WHERE uid=? AND copyparty_url=? AND wark=?",
                                   (uid, vpath, wark)).fetchone()
            return int(row["id"])

    def list(self, uid: str, pending_only: bool = False, limit: int = 2000) -> list[dict]:
        q = "SELECT * FROM receipts WHERE uid=?" + (" AND upload_confirmed=1 AND source_deleted=0" if pending_only else "")
        with self._lock:
            rows = self._db.execute(q + " ORDER BY id DESC LIMIT ?", (uid, limit)).fetchall()
        return [{k: r[k] for k in PUBLIC} for r in rows]

    def folder_of(self, uid: str, name: str, size: int) -> str | None:
        """The copyparty folder (vpath, e.g. "/alice/Trip") where a file of this name and size was confirmed before."""
        with self._lock:
            r = self._db.execute("SELECT copyparty_url FROM receipts WHERE uid=? AND filename=? AND size_bytes=? "
                                 "ORDER BY id DESC LIMIT 1", (uid, name, size)).fetchone()
        if r is None or "/" not in r["copyparty_url"]:
            return None
        return r["copyparty_url"].rsplit("/", 1)[0]

    def get(self, uid: str, rid: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM receipts WHERE uid=? AND id=?", (uid, rid)).fetchone()
        if r is None:
            return None
        out = {k: r[k] for k in PUBLIC}
        out["chunk_hashes"] = json.loads(r["chunk_hashes"])
        return out

    def mark(self, uid: str, rid: Any, chunk_ids: Any = None, source_checked: Any = None, source_deleted: Any = None) -> dict:
        """The page reports: it re-read the original (send the chunk ids it computed; they must equal the receipt's),
        or it deleted the original (only after a matching re-read)."""
        if not isinstance(rid, int) or isinstance(rid, bool):
            raise ValueError("id must be a receipt id")
        rec = self.get(uid, rid)
        if rec is None:
            raise LookupError("no such receipt")
        sets = {}
        if source_checked is not None:
            if source_checked is not True or not isinstance(chunk_ids, list):
                raise ValueError("source_checked needs the chunk ids of the re-read")
            if chunk_ids != rec["chunk_hashes"]:
                raise ValueError("the original no longer matches what was uploaded")
            sets["source_checked"] = 1
        if source_deleted is not None:
            if source_deleted is not True:
                raise ValueError("source_deleted can only be set")
            if not (rec["source_checked"] or sets.get("source_checked")):
                raise ValueError("the original must be re-read and match before it is deleted")
            sets["source_deleted"] = 1
        if not sets:
            raise ValueError("nothing to mark")
        with self._lock:
            self._db.execute("UPDATE receipts SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE uid=? AND id=?",
                             (*sets.values(), uid, rid))
            self._db.commit()
        return self.get(uid, rid) or {}
