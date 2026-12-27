"""Albums shared as a link (Google Photos, Google Drive): read, name, download to the NAS, import, then tidy up.

A person pastes a link on the bridge page (or the phone app sends it). The bridge reads the album, suggests a few
names (the first is used unless they pick or type another), downloads every original into a new folder inside that
person's own upload folder, and queues each file for import as it lands. The folder name becomes the Immich album,
as for any upload. Once a file is safely in Immich (same checksum) and automatic correction has finished with it
(or LINK_KEEP_DAYS have passed), the NAS copy the bridge itself downloaded is deleted: the owner chose "save to the
NAS, then Immich, handle all corrections and the NAS copy can be deleted". Files the bridge did not download are
never touched.

Every imported link stays watched (owner: "keep all import links and periodically check them for updates until the
link stops working"): every LINK_RECHECK_HOURS it is read again, files added since go into the same folder (so the
same Immich album) and files that failed are tried again. Files removed from the link stay in Immich. Watching ends
only when the link itself says nothing is shared (HTTP 401/403/404/410, an empty album, a sign-in page) on
GONE_CHECKS checks in a row over at least a day; a network or Google hiccup never ends it. The page can stop or
restart the watching of one import and check it now.

Only https links to the known services are read, and downloads only follow redirects to Google's own hosts, so a
pasted link cannot make the bridge fetch from the LAN.
"""

from __future__ import annotations

import collections
import hashlib
import html
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlparse

import requests

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (copyparty-immich-bridge)"
KEEP_DAYS = float(os.environ.get("LINK_KEEP_DAYS", "7"))
GONE_CHECKS = 3  # the link must say "nothing shared" this many checks in a row ...
GONE_SPAN_S = 24 * 3600  # ... over at least a day before the bridge stops watching it
MAX_ITEMS = 5000
MAX_FILE = 20 * 1024 ** 3
PAGE_HOSTS = {"photos.app.goo.gl", "photos.google.com", "goo.gl", "drive.google.com"}
FETCH_SUFFIXES = ("googleusercontent.com", "google.com", "goo.gl")
BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


class LinkError(Exception):
    """status = the HTTP answer for the page; gone = the link itself says it no longer shares anything (not a network
    hiccup), which is what ends the watching of an imported link."""

    def __init__(self, message: str, status: int = 400, gone: bool = False):
        super().__init__(message)
        self.status = status
        self.gone = gone


GONE_HTTP = {401, 403, 404, 410}


@dataclass
class Item:
    key: str
    url: str
    video: bool = False
    name: str = ""
    ts: int | None = None  # ms, as the service stores it
    tz: int = 0  # ms offset the service stores with it
    camera: str = ""


@dataclass
class Album:
    source: str
    title: str
    items: list[Item] = field(default_factory=list)


# ---------------------------------------------------------------------------------------------- reading the link


def _allowed(url: str, hosts) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host in hosts if isinstance(hosts, set) else host.endswith(hosts))


def _get(session: requests.Session, url: str, **kw) -> requests.Response:
    resp = session.get(url, headers={"User-Agent": UA}, timeout=kw.pop("timeout", 60), **kw)
    for hop in [*resp.history, resp]:
        if not _allowed(hop.url, FETCH_SUFFIXES):
            resp.close()
            raise LinkError("that link leads somewhere the bridge does not download from", gone=True)
    return resp


def read_album(url: str, session: requests.Session | None = None) -> Album:
    url = (url or "").strip()
    if not _allowed(url, PAGE_HOSTS):
        raise LinkError("paste a Google Photos shared album link (photos.app.goo.gl/...) or a Google Drive folder link")
    s = session or requests.Session()
    if urlparse(url).hostname == "drive.google.com":
        m = re.search(r"/folders/([A-Za-z0-9_-]{10,})", url)
        if not m:
            raise LinkError("that Google Drive link is not a folder link (drive.google.com/drive/folders/...)")
        return _read_drive(m.group(1), s)
    resp = _get(s, url)
    if resp.status_code != 200:
        raise LinkError(f"the album could not be opened (HTTP {resp.status_code}); is it still shared?",
                        gone=resp.status_code in GONE_HTTP)
    if not _allowed(resp.url, {"photos.google.com"}):
        raise LinkError("that link is not a Google Photos shared album", gone=True)
    return _parse_google_photos(resp.text)


def _parse_google_photos(page: str) -> Album:
    t = re.search(r'<meta property="og:title" content="([^"]*)"', page) or re.search(r"<title>([^<]*)", page)
    title = html.unescape(t.group(1)) if t else ""
    title = re.sub(r"\s+·\s.*$|\s+[-–]\s+Google Photos$", "", title).strip()  # "Trip · 25 Nov 2026", "... - Google Photos"
    starts = [(m.start(), m.group(1), m.group(2)) for m in
              re.finditer(r'\["(AF1Qip[\w-]+)",\["(https://lh3\.googleusercontent\.com/pw/[\w-]+)",(?=\d)', page)]
    items: dict[str, Item] = {}
    for n, (pos, key, link) in enumerate(starts):
        seg = page[pos:starts[n + 1][0] if n + 1 < len(starts) else pos + 6000]
        it = items.setdefault(key, Item(key=key, url=link))
        m = re.search(r"\],(\d{13}),\"[^\"]*\",(-?\d+),", seg)
        if m and it.ts is None:
            it.ts, it.tz = int(m.group(1)), int(m.group(2))
        it.video = it.video or "76647426" in seg  # the key Google Photos uses for a video's details
        cam = re.search(r'\[\d+,\d+,\d+,null,\["([^"]*)","([^"]+)"', seg)
        if cam and not it.camera:
            it.camera = cam.group(2)
    if not items:
        raise LinkError("no photos or videos were found in that album (is it shared with 'anyone with the link'?)", gone=True)
    return Album("Google Photos", title, list(items.values())[:MAX_ITEMS])


def _read_drive(folder: str, s: requests.Session) -> Album:
    resp = _get(s, f"https://drive.google.com/embeddedfolderview?id={folder}")
    if resp.status_code != 200:
        raise LinkError(f"the Drive folder could not be opened (HTTP {resp.status_code}); is it shared with anyone with the link?",
                        gone=resp.status_code in GONE_HTTP)
    page = resp.text
    t = re.search(r"<title>([^<]*)", page)
    entries = re.findall(r'id="entry-([^"]+)".*?flip-entry-title">([^<]+)<', page, re.S)
    items = [Item(key=i, url=f"https://drive.usercontent.google.com/download?id={i}&export=download&confirm=t",
                  name=html.unescape(n).strip(), video=n.lower().rsplit(".", 1)[-1] in {"mp4", "mov", "m4v", "avi", "mts", "insv"})
             for i, n in entries if "." in n]
    if not items:
        raise LinkError("no files were found in that Drive folder (subfolders are not read)", gone=True)
    return Album("Google Drive", html.unescape(t.group(1)).strip() if t else "", items[:MAX_ITEMS])


# ---------------------------------------------------------------------------------------------- naming


def clean_name(name: str) -> str:
    name = re.sub(r"\.{2,}", " ", BAD_NAME.sub(" ", name or "")).strip(" .")
    return re.sub(r"\s{2,}", " ", name)[:80]


def album_days(album: Album) -> list[str]:
    days = collections.Counter(datetime.fromtimestamp((i.ts + i.tz) / 1000, timezone.utc).strftime("%Y-%m-%d")
                               for i in album.items if i.ts)
    return [d for d, _ in days.most_common()]


def short_camera(model: str) -> str:
    for brand in ("GoPro ", "Insta360 "):
        if model.startswith(brand):
            return model[len(brand):]
    return model


def suggest_names(album: Album, place: str = "", today: str | None = None) -> list[str]:
    """Up to 4 names, best first. The first is what happens when the person just presses Import."""
    days = album_days(album)
    day = days[0] if days else (today or datetime.now().strftime("%Y-%m-%d"))
    cams = collections.Counter(short_camera(i.camera) for i in album.items if i.camera)
    camera = cams.most_common(1)[0][0] if cams else ""
    title = clean_name(album.title)
    tday = "" if not title else title if day in title else f"{title} {day}"
    picks = [f"{place} {day}" if place else "", f"{place} {day} {camera}" if place and camera else "", tday, title,
             f"{camera} {day}" if camera else "", f"Shared album {day}"]
    out: list[str] = []
    for p in picks:
        p = clean_name(p)
        if p and p.lower() not in {o.lower() for o in out}:
            out.append(p)
    return out[:4]


def library_around(client, album: Album) -> list[dict]:
    """The person's own Immich assets taken from 12 hours before to 12 hours after the album ([] when unknown)."""
    stamps = [i.ts for i in album.items if i.ts]  # the instant the service stores (a zone-less camera can be hours off)
    if not stamps or client is None:
        return []
    start = datetime.fromtimestamp(min(stamps) / 1000, timezone.utc) - timedelta(hours=12)
    end = datetime.fromtimestamp(max(stamps) / 1000, timezone.utc) + timedelta(hours=12)
    out: list[dict] = []
    try:
        for page in range(1, 6):
            body = client.search_metadata({"takenAfter": start.isoformat(), "takenBefore": end.isoformat(),
                                           "withExif": True, "size": 1000, "page": page})
            got = body.get("assets") or {}
            out += got.get("items") or []
            if not got.get("nextPage"):
                break
    except Exception as ex:  # noqa: BLE001 - a suggestion or an estimate is never worth failing for
        log.info("could not look at the library around a shared album: %s", ex)
    return out


def place_from_library(client, album: Album, around: list[dict] | None = None) -> str:
    """The town of the person's own geotagged Immich photos taken during the album's time, or ''."""
    towns = collections.Counter()
    for a in library_around(client, album) if around is None else around:
        ex = a.get("exifInfo") or {}
        if ex.get("city"):
            towns[ex["city"]] += 1
    return towns.most_common(1)[0][0] if towns else ""


def _second(value) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def look_alikes_in_library(album: Album, around: list[dict]) -> int:
    """How many album items look like an asset the person already has: the same photo/video kind taken at the same
    second, or the same file name. Only an estimate: Immich itself recognises exact copies by their bytes."""
    seconds, names = set(), set()
    for a in around:
        video = a.get("type") == "VIDEO"
        for v in (a.get("fileCreatedAt"), (a.get("exifInfo") or {}).get("dateTimeOriginal")):
            s = _second(v)
            if s is not None:
                seconds.add((video, s))
        if a.get("originalFileName"):
            names.add(a["originalFileName"].lower())
    return sum(1 for i in album.items
               if (i.ts and (i.video, i.ts // 1000) in seconds) or (i.name and i.name.lower() in names))


# ---------------------------------------------------------------------------------------------- jobs


@dataclass
class Person:
    """What the link importer needs of one person: where their folder is, their worker, their Immich."""
    uid: str
    folder: str
    enqueue: Callable[[str, str], bool]
    client: object
    state: object


class LinkImports:
    def __init__(self, db_path: str, person: Callable[[str], Person | None], corrections_done: Callable[[str, str], bool] = lambda uid, asset: True,
                 session_factory: Callable[[], requests.Session] = requests.Session, clock: Callable[[], float] = time.time,
                 correction_of: Callable[[str, str], str | None] = lambda uid, asset: None,
                 recheck_s: Callable[[], float] = lambda: 6 * 3600, can_check: Callable[[], bool] = lambda: True,
                 on_event: Callable[[str, str], None] = lambda level, msg: None):
        self._person = person
        self._corrections_done = corrections_done
        self._correction_of = correction_of  # 'done' | 'checked' | 'waiting', or None when nothing corrects this person's files
        self._session = session_factory
        self._clock = clock
        self._recheck_s = recheck_s  # how often a kept link is read again for new files (0 = never)
        self._can_check = can_check  # False while imports are paused or Immich is overloaded
        self._on_event = on_event  # (level, message) for MQTT: new files found, a link stopped working
        self._checking: set[str] = set()
        self._lock = threading.Lock()
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, uid TEXT, url TEXT, source TEXT, name TEXT,
            folder TEXT, created REAL, state TEXT, total INTEGER, done INTEGER, skipped INTEGER, failed INTEGER, bytes INTEGER,
            error TEXT)""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, job TEXT, uid TEXT, size INTEGER,
            sha1 TEXT, added REAL, deleted_at REAL)""")
        # every link stays watched: read again every recheck_s for files added since, until the link stops working
        self._db.execute("CREATE TABLE IF NOT EXISTS seen (job TEXT, key TEXT, PRIMARY KEY (job, key))")
        for table, col in (("jobs", "earlier INTEGER DEFAULT 0"), ("files", "key TEXT"), ("jobs", "watch INTEGER DEFAULT 1"),
                           ("jobs", "checked REAL"), ("jobs", "next_check REAL"), ("jobs", "link TEXT DEFAULT 'ok'"),
                           ("jobs", "link_error TEXT"), ("jobs", "gone_since REAL"), ("jobs", "gone_checks INTEGER DEFAULT 0"),
                           ("jobs", "found_later INTEGER DEFAULT 0"), ("jobs", "last_found INTEGER DEFAULT 0"),
                           ("jobs", "last_found_at REAL"), ("jobs", "removed INTEGER DEFAULT 0"), ("jobs", "watch_end TEXT")):
            if col.split()[0] not in {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
        self._db.execute("UPDATE jobs SET state='stopped', error=CASE WHEN watch=1 THEN 'the bridge restarted during the download; "
                         "the next check of the link carries on' ELSE 'the bridge restarted during the download; paste the link again "
                         "to finish' END, next_check=CASE WHEN watch=1 THEN 0 ELSE next_check END WHERE state='running'")
        self._db.commit()
        self._looked: dict[tuple[str, str], tuple[float, Album]] = {}

    # -- looking ---------------------------------------------------------------------------------------

    def _album(self, url: str, uid: str) -> Album:
        key = (uid, url.strip())
        hit = self._looked.get(key)
        if hit and self._clock() - hit[0] < 600:
            return hit[1]
        album = read_album(url, self._session())
        self._looked[key] = (self._clock(), album)
        return album

    def inspect(self, url: str, uid: str) -> dict:
        p = self._person(uid)
        if p is None:
            raise LinkError("unknown person", 404)
        album = self._album(url, uid)
        around = library_around(p.client, album)
        names = suggest_names(album, place_from_library(p.client, album, around))
        days = album_days(album)
        before = self._imported_keys(uid, album)
        fresh = Album(album.source, album.title, [i for i in album.items if i.key not in before])
        return {"source": album.source, "title": album.title, "photos": sum(not i.video for i in album.items),
                "videos": sum(i.video for i in album.items), "days": sorted(days), "suggestions": names,
                "folder": os.path.basename(p.folder.rstrip("/")) if p.folder else "",
                "imported_before": len(before), "look_alikes": look_alikes_in_library(fresh, around)}

    def _imported_keys(self, uid: str, album: Album) -> set[str]:
        """The album items this person already got through a link (they are skipped, not downloaded again)."""
        keys = [i.key for i in album.items]
        with self._lock:
            got = {r[0] for r in self._db.execute("SELECT DISTINCT key FROM files WHERE uid=? AND key IS NOT NULL", (uid,))}
        return {k for k in keys if k in got}

    # -- importing -------------------------------------------------------------------------------------

    def start(self, url: str, name: str, uid: str) -> dict:
        p = self._person(uid)
        if p is None:
            raise LinkError("unknown person", 404)
        if not p.folder or not os.path.isdir(p.folder):
            raise LinkError("this person has no upload folder the bridge can see", 409)
        if not os.access(p.folder, os.W_OK):
            raise LinkError("the bridge can only read the upload folders; re-run the installer with WRITABLE=1 "
                            "(see INSTALL.md) so it can save shared albums", 409)
        name = clean_name(name)
        if not name:
            raise LinkError("give the album a name")
        album = self._album(url, uid)
        dest = os.path.join(p.folder, name)
        if os.path.relpath(os.path.realpath(dest), os.path.realpath(p.folder)).startswith(".."):
            raise LinkError("that name is not allowed")
        jid = uuid.uuid4().hex[:12]
        with self._lock:
            self._db.execute(f"INSERT INTO jobs ({','.join(self._COLS)}) VALUES ({','.join('?' * len(self._COLS))})",
                             (jid, uid, url.strip(), album.source, name, dest, self._clock(), "running", len(album.items), 0, 0, 0, 0, None, 0,
                              1, self._clock(), None, "ok", None, None, 0, 0, 0, None, 0, None))
            self._db.commit()
        threading.Thread(target=self._run, args=(jid, album, dest, p), name=f"link-{jid}", daemon=True).start()
        log.info("link import %s for %s: %d files from %s into %s", jid, uid, len(album.items), album.source, name)
        return self.job(jid)

    def _bump(self, jid: str, **delta) -> None:
        sets = ", ".join(f"{k}={k}+?" for k in delta)
        with self._lock:
            self._db.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*delta.values(), jid))
            self._db.commit()

    def _seen(self, jid: str, keys) -> None:
        with self._lock:
            self._db.executemany("INSERT OR IGNORE INTO seen (job, key) VALUES (?,?)", [(jid, k) for k in keys])
            self._db.commit()

    def _run(self, jid: str, album: Album, dest: str, p: Person, later: bool = False) -> None:
        s = self._session()
        before = self._imported_keys(p.uid, album)
        try:
            os.makedirs(dest, exist_ok=True)
            for it in album.items:
                if it.key in before:
                    self._bump(jid, earlier=1)  # came in through this link before
                    continue
                try:
                    got = self._download(s, it, dest)
                except Exception as ex:  # noqa: BLE001 - one bad file never stops the album
                    log.warning("link import %s: %s failed: %s", jid, it.name or it.key, ex)
                    self._bump(jid, failed=1)
                    continue
                if got is None:
                    self._bump(jid, skipped=1)
                    self._seen(jid, [it.key])  # same bytes already there: never downloaded again
                    continue
                path, size, sha1 = got
                with self._lock:
                    self._db.execute("INSERT OR REPLACE INTO files (path, job, uid, size, sha1, added, deleted_at, key) "
                                     "VALUES (?,?,?,?,?,?,NULL,?)", (path, jid, p.uid, size, sha1, self._clock(), it.key))
                    self._db.commit()
                self._bump(jid, done=1, bytes=size, **({"found_later": 1, "last_found": 1} if later else {}))
                p.enqueue(path, "shared link")
            state, err = "finished", None
        except Exception as ex:  # noqa: BLE001
            log.exception("link import %s stopped", jid)
            state, err = "failed", str(ex)[:300]
        with self._lock:
            self._db.execute("UPDATE jobs SET state=?, error=? WHERE id=?", (state, err, jid))
            self._db.commit()

    # -- watching: a kept link is read again for files added later, until the link stops working ------------------

    def check_due(self) -> int:
        """Reads every watched link whose check is due; returns how many were read."""
        every = self._recheck_s()
        if not every or not self._can_check():
            return 0
        now = self._clock()
        with self._lock:
            rows = self._db.execute("SELECT id FROM jobs WHERE watch=1 AND state!='running' AND "
                                    "COALESCE(next_check, COALESCE(checked, created) + ?) <= ? ORDER BY created", (every, now)).fetchall()
        for (jid,) in rows:
            try:
                self.check(jid)
            except Exception:  # noqa: BLE001 - one odd link never stops the others
                log.exception("checking shared link %s failed", jid)
        return len(rows)

    def check(self, jid: str) -> dict:
        """Reads one link again now: downloads what was added since (and retries what failed), notes what went away,
        and after GONE_CHECKS answers of "nothing shared" over GONE_SPAN_S stops watching it."""
        with self._lock:
            row = self._db.execute("SELECT uid, url, folder, name, state, watch, gone_since, gone_checks, done, skipped, earlier "
                                   "FROM jobs WHERE id=?", (jid,)).fetchone()
            if row is None or row[4] == "running" or jid in self._checking:
                return self.job(jid) if row else {}
            self._checking.add(jid)
        try:
            return self._check(jid, *row)
        finally:
            with self._lock:
                self._checking.discard(jid)

    def _check(self, jid, uid, url, dest, name, state, watch, gone_since, gone_checks, done, skipped, earlier) -> dict:
        now, every = self._clock(), self._recheck_s() or 6 * 3600
        p = self._person(uid)
        if p is None:
            return self.job(jid)
        try:
            album = read_album(url, self._session())
        except (LinkError, requests.RequestException) as ex:
            gone = isinstance(ex, LinkError) and ex.gone
            msg = str(ex)[:300]
            with self._lock:
                if gone:
                    since, n = gone_since or now, (gone_checks or 0) + 1
                    stop = n >= GONE_CHECKS and now - since >= GONE_SPAN_S
                    self._db.execute("UPDATE jobs SET checked=?, next_check=?, link=?, link_error=?, gone_since=?, gone_checks=?, "
                                     "watch=?, watch_end=? WHERE id=?",
                                     (now, now + every, "gone" if stop else "failing", msg, since, n, 0 if stop else 1,
                                      f"the link stopped working ({msg})" if stop else None, jid))
                else:  # the network or Google had a moment: never counts as the link going away
                    self._db.execute("UPDATE jobs SET checked=?, next_check=?, link='unreachable', link_error=? WHERE id=?",
                                     (now, now + every, msg, jid))
                self._db.commit()
            if gone and stop:
                log.info("shared link %s (%s) stopped working; no longer watched: %s", jid, name, msg)
                self._on_event("warn", f"shared link {jid}: stopped working, no longer checked for new files")
            else:
                log.info("shared link %s (%s) could not be read (%s): %s", jid, name, "says nothing is shared" if gone else "network", msg)
            return self.job(jid)
        keys = {i.key for i in album.items}
        with self._lock:
            mine = {r[0] for r in self._db.execute("SELECT key FROM files WHERE job=? AND key IS NOT NULL", (jid,))}
            keyless = self._db.execute("SELECT COUNT(*) FROM files WHERE job=? AND key IS NULL", (jid,)).fetchone()[0]
            seen = {r[0] for r in self._db.execute("SELECT key FROM seen WHERE job=?", (jid,))}
        if keyless and not seen:  # imported before the bridge kept each item's key: adopt what the link holds now
            self._seen(jid, keys)
            seen = keys
            log.info("shared link %s (%s): older import without item keys; the %d items there now count as imported", jid, name, len(keys))
        before = self._imported_keys(uid, album)
        new = [i for i in album.items if i.key not in before and i.key not in seen]
        with self._lock:
            self._db.execute("UPDATE jobs SET checked=?, next_check=?, link='ok', link_error=NULL, gone_since=NULL, gone_checks=0, "
                             "removed=?, last_found=0 WHERE id=?", (now, now + every, len(mine - keys), jid))
            if new:
                self._db.execute("UPDATE jobs SET state='running', error=NULL, failed=0, total=?, last_found_at=? WHERE id=?",
                                 (done + skipped + (earlier or 0) + len(new), now, jid))
            self._db.commit()
        if not new:
            return self.job(jid)
        log.info("shared link %s (%s): %d new file(s) since the last check", jid, name, len(new))
        self._run(jid, Album(album.source, album.title, new), dest, p, later=True)
        got = self.job(jid).get("last_found", 0)
        if got:
            self._on_event("info", f"shared link {jid}: {got} new file(s) found and queued for Immich")
        return self.job(jid)

    def set_watch(self, jid: str, uid: str, on: bool) -> dict:
        with self._lock:
            self._db.execute("UPDATE jobs SET watch=?, watch_end=?, next_check=?, gone_since=NULL, gone_checks=0, "
                             "link=CASE WHEN ? THEN 'ok' ELSE link END WHERE id=? AND uid=?",
                             (int(on), None if on else "stopped by you", self._clock() if on else None, int(on), jid, uid))
            self._db.commit()
        return self.job(jid)

    def check_soon(self, jid: str, uid: str) -> dict:
        """'Check now' on the page: reads the link in the background."""
        j = self.job(jid)
        if not j or j["uid"] != uid:
            raise LinkError("no such import", 404)
        threading.Thread(target=self.check, args=(jid,), name=f"link-check-{jid}", daemon=True).start()
        return j

    def problems(self, since: float, until: float) -> list[tuple[str, int]]:
        """For the nightly review: watched links that could not be read, and imports with failed downloads, as code words."""
        with self._lock:
            rows = self._db.execute("SELECT watch, link, failed, checked, created FROM jobs").fetchall()
        kinds = [f"links:{link}" for watch, link, _, checked, _ in rows
                 if watch and link in ("unreachable", "failing") and since <= (checked or 0) < until]
        kinds += ["links:download_failed" for _, _, failed, checked, created in rows
                  if (failed or 0) > 0 and since <= max(checked or 0, created or 0) < until]
        return sorted((k, kinds.count(k)) for k in set(kinds))

    def summary(self) -> dict:
        """Counts for MQTT (no album names: the broker is open on the network)."""
        with self._lock:
            rows = self._db.execute("SELECT watch, link, found_later, checked, next_check, last_found_at FROM jobs").fetchall()
        w = [r for r in rows if r[0]]
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else "none"  # noqa: E731
        return {"imports": len(rows), "watching": len(w), "link_ok": sum(r[1] == "ok" for r in w),
                "link_unreachable": sum(r[1] == "unreachable" for r in w), "link_failing": sum(r[1] == "failing" for r in w),
                "stopped": len(rows) - len(w), "found_later": sum(r[2] or 0 for r in rows),
                "last_check": iso(max((r[3] or 0 for r in rows), default=0)),
                "next_check": iso(min((r[4] for r in w if r[4]), default=0)),
                "last_found_at": iso(max((r[5] or 0 for r in rows), default=0))}

    def _download(self, s: requests.Session, it: Item, dest: str) -> tuple[str, int, str] | None:
        url = it.url + ("=dv" if it.video else "=d") if "googleusercontent.com/pw/" in it.url else it.url
        with _get(s, url, stream=True, timeout=(15, 300)) as resp:
            if resp.status_code != 200:
                raise LinkError(f"HTTP {resp.status_code}")
            kind = resp.headers.get("Content-Type", "")
            if not (kind.startswith("image/") or kind.startswith("video/") or kind == "application/octet-stream"):
                raise LinkError(f"not a photo or video ({kind or 'unknown type'})")
            cd = resp.headers.get("Content-Disposition", "")
            m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", cd)
            name = clean_name(requests.utils.unquote(m.group(1) or m.group(2)) if m else it.name) or f"{it.key[-10:]}.{'mp4' if it.video else 'jpg'}"
            part = os.path.join(dest, f".{name}.part")
            h, size = hashlib.sha1(), 0
            with open(part, "wb") as fh:
                for chunk in resp.iter_content(1 << 20):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise LinkError("file too big")
                    h.update(chunk)
                    fh.write(chunk)
        sha1 = h.hexdigest()
        final = os.path.join(dest, name)
        if os.path.exists(final):
            if os.path.getsize(final) == size and _sha1(final) == sha1:
                os.remove(part)
                return None  # already here (a second paste of the same link)
            stem, dot, ext = name.rpartition(".")
            final = os.path.join(dest, f"{stem or name}_{it.key[-6:]}{dot}{ext if stem else ''}")
            if os.path.exists(final):
                os.remove(part)
                return None
        os.rename(part, final)
        return final, size, sha1

    # -- reporting -------------------------------------------------------------------------------------

    _COLS = ("id", "uid", "url", "source", "name", "folder", "created", "state", "total", "done", "skipped", "failed", "bytes",
             "error", "earlier", "watch", "checked", "next_check", "link", "link_error", "gone_since", "gone_checks", "found_later",
             "last_found", "last_found_at", "removed", "watch_end")

    def job(self, jid: str) -> dict:
        with self._lock:
            row = self._db.execute(f"SELECT {','.join(self._COLS)} FROM jobs WHERE id=?", (jid,)).fetchone()
        return self._view(row) if row else {}

    def jobs(self, uid: str | None = None, limit: int = 10) -> list[dict]:
        with self._lock:
            q = f"SELECT {','.join(self._COLS)} FROM jobs" + (" WHERE uid=?" if uid else "") + " ORDER BY created DESC LIMIT ?"
            rows = self._db.execute(q, ((uid, limit) if uid else (limit,))).fetchall()
        out = []
        for r in rows:
            v = self._view(r)
            v["stages"] = self.stages(v["id"], v["uid"])
            v["kept_on_nas"] = v["stages"]["on_nas"]
            out.append(v)
        return out

    def stages(self, jid: str, uid: str) -> dict:
        """Where each downloaded file of one import is now: on the NAS, uploading, in Immich (or refused), corrected."""
        with self._lock:
            files = self._db.execute("SELECT path, deleted_at FROM files WHERE job=?", (jid,)).fetchall()
        st = dict.fromkeys(("downloaded", "on_nas", "uploading", "in_immich", "not_taken", "corrected", "checked", "waiting"), 0)
        st["not_taken_reason"] = ""
        p = self._person(uid)
        for path, deleted_at in files:
            st["downloaded"] += 1
            st["on_nas"] += deleted_at is None
            rec = p.state.get(path) if p is not None and p.state is not None else None
            if rec is None or rec.status not in ("imported", "duplicate", "failed", "skipped"):
                st["uploading"] += 1
                continue
            if rec.status in ("failed", "skipped"):
                st["not_taken"] += 1
                st["not_taken_reason"] = st["not_taken_reason"] or (rec.error or "")
                continue
            st["in_immich"] += 1
            stage = self._correction_of(uid, rec.asset_id or "")
            if stage in ("done", "checked", "waiting"):
                st["corrected" if stage == "done" else stage] += 1
        st["corrects"] = self._correction_of(uid, "") is not None  # does anything correct this person's files?
        return st

    def _view(self, row) -> dict:
        v = dict(zip(self._COLS, row))
        v.pop("folder", None)
        v.pop("url", None)  # the link itself is not shown back (it is the album's key)
        v["watching"] = bool(v.pop("watch"))
        if v["watching"] and v["next_check"] is None and self._recheck_s():
            v["next_check"] = (v["checked"] or v["created"] or 0) + self._recheck_s()
        return v

    # -- tidying the NAS copies ------------------------------------------------------------------------

    def cleanup(self) -> int:
        """Deletes NAS copies this bridge downloaded once Immich has the same bytes and correction is done."""
        with self._lock:
            rows = self._db.execute("SELECT path, uid, size, sha1, added FROM files WHERE deleted_at IS NULL").fetchall()
        removed, folders = 0, set()
        for path, uid, size, sha1, added in rows:
            p = self._person(uid)
            if p is None:
                continue
            if not os.path.exists(path):
                self._mark_deleted(path)
                continue
            rec = p.state.get(path)
            if rec is None or rec.status not in ("imported", "duplicate") or rec.sha1 != sha1:
                continue
            try:
                if os.path.getsize(path) != size or not self._in_immich(p.client, rec.asset_id, sha1, path):
                    continue
            except Exception as ex:  # noqa: BLE001 - when in doubt, keep the file
                log.info("keeping %s for now (%s)", path, ex)
                continue
            done = self._corrections_done(uid, rec.asset_id or "")
            if not done and self._clock() - (added or 0) < KEEP_DAYS * 86400:
                continue
            try:
                os.remove(path)
            except OSError as ex:
                log.warning("could not delete the NAS copy %s: %s", path, ex)
                continue
            self._mark_deleted(path)
            folders.add(os.path.dirname(path))
            removed += 1
        for d in folders:
            try:
                os.rmdir(d)  # only when nothing else is in it
            except OSError:
                pass
        if removed:
            log.info("deleted %d NAS copies of shared-album files that are safely in Immich", removed)
        return removed

    @staticmethod
    def _in_immich(client, asset_id: str | None, sha1: str, path: str) -> bool:
        if asset_id and asset_id != "present":
            try:
                a = client.get_asset(asset_id)
                return bool(a) and not a.get("isTrashed")
            except Exception:  # noqa: BLE001
                return False
        return client.find_by_checksum(sha1, ref_id=path) is not None

    def _mark_deleted(self, path: str) -> None:
        with self._lock:
            self._db.execute("UPDATE files SET deleted_at=? WHERE path=?", (self._clock(), path))
            self._db.commit()


def _sha1(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()

