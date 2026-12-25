"""Browser uploads: the bridge speaks copyparty's up2k protocol on behalf of the signed-in person.

The page cannot call copyparty itself (copyparty's CORS strips auth and allows only GET/HEAD), so the bridge proxies
the three up2k calls it needs. Two ways to log in to copyparty:
- by naming the person (COPYPARTY_IDENTITY_KEY_FILE): copyparty is told to believe a user header (its --idp-h-usr)
  only on requests that also carry a secret header (its --idp-h-key). The secret is that header's NAME, read from a
  root-only file, never stored or logged. The user is the person's own volume name, from their bridge record (the
  folder <name>-<their Immich id> is volume /<name>), never from the page, and copyparty applies that user's own rights;
- otherwise (older setups) THAT person's own copyparty login, saved write-only in uploads.json.

    ls         GET  <volume>/<folder>/?ls             what is already there (final files, partials)
    handshake  POST <volume>/<folder>/  {name, size, lmod, hash[]}   -> wark, needed chunk ids, purl
    chunk      POST <purl>  X-Up2k-Wark / X-Up2k-Hash, one chunk streamed straight through

Rules this module enforces (copyparty bans the source address for 24 h after ~9 bad requests):
- Paths are pinned under the person's own volume: no "..", no hidden parts, no absolute paths, no ".PARTIAL" names.
  The browser never names a copyparty URL; chunk targets come from the handshake the bridge itself proxied.
- A 401/403 from copyparty stops that person's uploads AT ONCE, until they save a password that works. Never retried.
  When naming the person, a 401 stops EVERYONE's uploads until the key file changes (it is re-read then), and
  a 403 counts towards the person's pause (a missing write permission, or this device's address banned).
- Failed logins: at most 3 per person and per client address an hour (copyparty bans at 9 an hour).
- 422s and other refusals: the person is paused for a while after 5 in 2 minutes (copyparty bans at 9).
- X-Forwarded-For to copyparty is exactly one value, the real client address (from the trusted reverse proxy's header
  only when the socket peer IS that proxy), so a ban lands on the client, not on the bridge.
- Each chunk POST is capped at that file's own up2k chunk size and streamed, never held in memory.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

import requests

log = logging.getLogger(__name__)

STORE_VERSION = 1
CHUNK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{44}$")
MAX_PART = 255
MAX_PATH = 1024
MAX_FILE_SIZE = 1 << 50  # sanity bound only (1 PiB); copyparty itself has no limit here
MAX_CHUNKS = 1 << 16  # up2k_chunksize keeps a file far below this
STREAM_SLICE = 1 << 20  # 1 MiB pieces between the browser and copyparty
CHUNK_SLACK = 0  # one chunk per POST: the body is exactly that chunk's length
WARK_TTL_S = 24 * 3600
MAX_PARALLEL_CHUNKS = 8  # per person; the page uses 4 by default

# Guard windows. copyparty: wrong password 9 in 60 min, 403 9 in 2 min, 422 9 in 2 min -> 24 h ban (per address).
AUTH_WINDOW_S, AUTH_LIMIT = 3600, 3
BAD_WINDOW_S, BAD_LIMIT = 120, 5
NOTFOUND_WINDOW_S, NOTFOUND_LIMIT = 3600, 20  # copyparty --ban-404 default is 50 an hour

BUSY_TRIES, BUSY_WAIT_S = 6, 1.0  # a handshake answered 503 "server busy"

DEFAULT_SETTINGS: dict[str, Any] = {
    "parallel": 4,
    "auto_folders": True,
    "recreate_structure": False,
    "smallest_first": False,
    "trigger_extensions": ["lrv", "insv", "insp"],
    "delete_originals": False,
}


def up2k_chunksize(size: int) -> int:
    """Exact port of copyparty's up2k_chunksize (and the app's computeChunkSizeBytes). A protocol invariant: never tune."""
    chunksize = 1024 * 1024
    stepsize = 512 * 1024
    while True:
        for mul in (1, 2):
            nchunks = 0 if size <= 0 else -(-size // chunksize)
            if nchunks <= 256 or (chunksize >= 32 * 1024 * 1024 and nchunks <= 4096):
                return chunksize
            chunksize += stepsize
            stepsize *= mul


def chunk_count(size: int) -> int:
    return 0 if size <= 0 else -(-size // up2k_chunksize(size))


def chunk_id(data: bytes) -> str:
    """up2k chunk id: base64url of the first 33 bytes of sha512(chunk). Matches the app's chunkIdOf."""
    import hashlib

    return base64.urlsafe_b64encode(hashlib.sha512(data).digest()[:33]).decode()


# -- errors ---------------------------------------------------------------------------------------------------------


class UploadError(Exception):
    """A refusal or failure the page shows. `kind` follows the app's UploadFailureKind names, plus the bridge's own
    "invalid" (bad request from the page), "needs_password" (no working copyparty login saved) and "guard" (paused
    before copyparty would ban)."""

    def __init__(self, status: int, kind: str, message: str, detail: str = "", extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.detail = detail
        self.extra = extra or {}

    def payload(self) -> dict:
        out = {"error": self.message, "kind": self.kind}
        if self.detail:
            out["detail"] = self.detail
        out.update(self.extra)
        return out


def _invalid(msg: str) -> UploadError:
    return UploadError(400, "invalid", msg)


# -- paths ----------------------------------------------------------------------------------------------------------


def _check_part(part: str, what: str) -> str:
    if not isinstance(part, str):
        raise _invalid(f"{what} must be text")
    part = unicodedata.normalize("NFC", part)
    if not part or part in (".", ".."):
        raise _invalid(f"{what} has an empty, '.' or '..' part")
    if part.startswith("."):
        raise _invalid(f"{what} may not start with a dot (hidden)")
    if part != part.strip() and part.strip() == "":
        raise _invalid(f"{what} is blank")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in part) or "\\" in part or "/" in part:
        raise _invalid(f"{what} has a slash, backslash or control character")
    if len(part.encode()) > MAX_PART:
        raise _invalid(f"{what} is too long")
    return part


def clean_folder(folder: Any) -> list[str]:
    """The folder inside the person's volume, as parts; '' = the volume root. Refuses anything that could leave it."""
    if folder is None or folder == "":
        return []
    if not isinstance(folder, str):
        raise _invalid("folder must be text")
    if folder.startswith("/") or folder.startswith("~") or re.match(r"^[A-Za-z]:", folder):
        raise _invalid("folder must be relative to your own upload folder")
    if len(folder.encode()) > MAX_PATH:
        raise _invalid("folder is too long")
    parts = [p for p in folder.split("/")]
    if parts and parts[-1] == "":
        parts = parts[:-1]  # one trailing slash is fine
    return [_check_part(p, "folder") for p in parts]


def clean_name(name: Any) -> str:
    name = _check_part(name, "file name")
    if name.lower().endswith(".partial"):
        raise _invalid("file name may not end in .PARTIAL")
    return name


def clean_volume(volume: Any) -> str:
    """A copyparty volume as a URL path: '/<one part>'."""
    if not isinstance(volume, str):
        raise _invalid("volume must be text")
    v = volume.strip().strip("/")
    _check_part(v, "volume")
    return "/" + v


def url_path(volume: str, parts: list[str]) -> str:
    """'/vol/a%20b/c/' for volume '/vol' and parts ['a b', 'c'] (always ends in '/')."""
    out = volume.rstrip("/") + "/"
    for p in parts:
        out += urllib.parse.quote(p, safe="") + "/"
    return out


def pinned_purl(purl: Any, volume: str) -> str:
    """copyparty's purl, checked to sit inside the person's volume; returned URL-encoded."""
    if not isinstance(purl, str) or not purl:
        raise UploadError(502, "server", "copyparty did not say where to send the file")
    raw = urllib.parse.unquote(purl)
    if not raw.startswith("/"):
        raw = "/" + raw
    parts = [p for p in raw.split("/") if p != ""]
    vol = volume.strip("/")
    if not parts or parts[0] != vol or any(p in (".", "..") for p in parts):
        raise UploadError(502, "server", "copyparty answered with a location outside your upload folder; refused")
    return url_path("/" + vol, parts[1:])


def person_volume(folders: list[str], immich_id: str) -> str | None:
    """The copyparty volume of a person: their folder named <name>-<immich id> is volume /<name>. None when the
    person has no such folder (or no known Immich id): then nothing is uploaded for them through the service account."""
    iid = (immich_id or "").strip()
    if not iid:
        return None
    for f in folders or []:
        base = os.path.basename(str(f).rstrip("/"))
        if base.endswith("-" + iid):
            name = base[: -len(iid) - 1]
            if name and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name) and not name.startswith("."):
                return "/" + name
    return None


class CopypartyIdentity:
    """Tells copyparty who a request is for, without a password. The key (a secret header NAME, one line) lives in a
    root-only file mounted read-only; it is read at start and again whenever the file changes, so changing it needs no
    restart. It is never stored elsewhere, put in an answer, or logged."""

    KEY_RE = re.compile(r"^[a-z][a-z0-9-]{15,127}$")

    def __init__(self, path: str, user_header: str = "X-Bridge-User"):
        self.path = path
        self.user_header = user_header
        self._lock = threading.Lock()
        self._key: str | None = None
        self._stamp: tuple | None = None
        self._warned = False
        self.refused: str = ""  # why copyparty refused the key; cleared when the file changes
        self._read()

    def _read(self) -> None:
        try:
            st = os.stat(self.path)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp == self._stamp:
                return
            with open(self.path, encoding="utf-8") as fh:
                key = fh.read().strip()
        except (OSError, ValueError) as ex:
            if not self._warned:
                log.warning("copyparty identity key file %s can't be read (%s)", self.path, type(ex).__name__)
                self._warned = True
            self._key, self._stamp = None, None
            return
        self._warned = False
        changed = self._stamp is not None
        self._key, self._stamp = (key if self.KEY_RE.match(key) else None), stamp
        if self._key is None:
            log.error("copyparty identity key file %s must hold one header name: 16 or more of a-z 0-9 -", self.path)
        if changed or self.refused:
            self.refused = ""
            log.info("copyparty identity key file changed; uploads may continue")

    def key(self) -> str | None:
        with self._lock:
            self._read()
            return self._key

    def refuse(self, why: str) -> None:
        with self._lock:
            self.refused = why


# -- client address -------------------------------------------------------------------------------------------------


def parse_trusted(raw: str | list[str]) -> list:
    items = raw if isinstance(raw, list) else [s for s in re.split(r"[,\s]+", raw or "") if s]
    nets = []
    for item in items:
        try:
            nets.append(ipaddress.ip_network(item.strip(), strict=False))
        except ValueError:
            log.warning("TRUSTED_PROXIES entry %r is not an address or network; ignored", item)
    return nets


def client_ip(peer: str, forwarded_for: str | None, trusted: list) -> str:
    """The real client address: the trusted proxy's X-Forwarded-For when the socket peer is that proxy, else the peer.
    With several values, the last one is the one the trusted proxy itself added."""
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if forwarded_for and any(peer_ip in n for n in trusted):
        last = forwarded_for.split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(last))
        except ValueError:
            pass
    return str(peer_ip)


def from_proxy(peer: str, trusted: list) -> bool:
    """True when the socket peer is the trusted reverse proxy itself: only then can its identity headers be believed."""
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in trusted)


# -- guard ----------------------------------------------------------------------------------------------------------


class Guard:
    """Keeps each person (and each client address) well under copyparty's ban thresholds."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._auth: dict[str, list[float]] = {}  # "p:<uid>" / "ip:<addr>" -> failed copyparty logins
        self._bad: dict[str, list[float]] = {}  # uid -> 422s and other refusals
        self._nf: dict[str, list[float]] = {}  # uid -> 404s
        self._blocked: dict[str, str] = {}  # uid -> why copyparty refused the saved login

    def _recent(self, book: dict[str, list[float]], key: str, window: float) -> list[float]:
        now = self._clock()
        kept = [t for t in book.get(key, []) if now - t < window]
        book[key] = kept
        return kept

    def blocked(self, uid: str) -> str | None:
        with self._lock:
            return self._blocked.get(uid)

    def block(self, uid: str, why: str) -> None:
        with self._lock:
            self._blocked[uid] = why

    def unblock(self, uid: str) -> None:
        with self._lock:
            self._blocked.pop(uid, None)

    def login_allowed(self, uid: str, ip: str) -> int:
        """0 = may try; else seconds until another login try is allowed."""
        with self._lock:
            waits = []
            for key in (f"p:{uid}", f"ip:{ip}"):
                times = self._recent(self._auth, key, AUTH_WINDOW_S)
                if len(times) >= AUTH_LIMIT:
                    waits.append(int(AUTH_WINDOW_S - (self._clock() - times[0])) + 1)
            return max(waits, default=0)

    def login_failed(self, uid: str, ip: str) -> None:
        with self._lock:
            now = self._clock()
            for key in (f"p:{uid}", f"ip:{ip}"):
                self._recent(self._auth, key, AUTH_WINDOW_S).append(now)

    def paused_for(self, uid: str) -> int:
        with self._lock:
            waits = []
            for book, window, limit in ((self._bad, BAD_WINDOW_S, BAD_LIMIT), (self._nf, NOTFOUND_WINDOW_S, NOTFOUND_LIMIT)):
                times = self._recent(book, uid, window)
                if len(times) >= limit:
                    waits.append(int(window - (self._clock() - times[0])) + 1)
            return max(waits, default=0)

    def refused(self, uid: str, notfound: bool = False) -> None:
        with self._lock:
            book, window = (self._nf, NOTFOUND_WINDOW_S) if notfound else (self._bad, BAD_WINDOW_S)
            self._recent(book, uid, window).append(self._clock())


# -- per-person store -----------------------------------------------------------------------------------------------


class UploadStore:
    """Per-person copyparty login and upload settings, in their own JSON file (mode 0600).
    The password is write-only: nothing here ever returns it to a caller outside this module."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._people: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            people = data.get("people") if isinstance(data, dict) else None
            self._people = {str(k): v for k, v in (people or {}).items() if isinstance(v, dict)}
        except FileNotFoundError:
            self._people = {}
        except (OSError, ValueError) as ex:
            log.error("could not read %s (%s); upload logins start empty", self.path, ex)
            self._people = {}

    def _save(self) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"v": STORE_VERSION, "people": self._people}, fh, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def login_of(self, uid: str) -> tuple[str, str, str] | None:
        """(copyparty user, password, volume) or None when no password is saved."""
        with self._lock:
            p = self._people.get(uid) or {}
            if not p.get("cp_password") or not p.get("volume"):
                return None
            return str(p.get("cp_user") or ""), str(p["cp_password"]), str(p["volume"])

    def save_login(self, uid: str, cp_user: str, password: str, volume: str) -> None:
        with self._lock:
            p = self._people.setdefault(uid, {})
            p.update({"cp_user": cp_user, "cp_password": password, "volume": volume, "saved": int(time.time())})
            self._save()

    def forget_login(self, uid: str) -> None:
        with self._lock:
            p = self._people.get(uid)
            if p and "cp_password" in p:
                p.pop("cp_password", None)
                self._save()

    def public(self, uid: str) -> dict:
        with self._lock:
            p = self._people.get(uid) or {}
            return {
                "cp_user": str(p.get("cp_user") or ""),
                "volume": str(p.get("volume") or ""),
                "password_set": bool(p.get("cp_password")),
                "settings": {**DEFAULT_SETTINGS, **(p.get("settings") or {})},
            }

    def update_settings(self, uid: str, data: Any) -> dict:
        if not isinstance(data, dict):
            raise _invalid("settings must be an object")
        clean: dict[str, Any] = {}
        for k, v in data.items():
            if k not in DEFAULT_SETTINGS:
                raise _invalid(f"unknown setting {k!r}")
            if k == "parallel":
                if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= MAX_PARALLEL_CHUNKS:
                    raise _invalid(f"parallel must be 1..{MAX_PARALLEL_CHUNKS}")
            elif k == "trigger_extensions":
                if not isinstance(v, list) or not all(isinstance(e, str) and re.match(r"^[A-Za-z0-9]{1,10}$", e.lstrip(".")) for e in v):
                    raise _invalid("trigger_extensions must be a list of extensions")
                v = sorted({e.lstrip(".").lower() for e in v})
            elif not isinstance(v, bool):
                raise _invalid(f"{k} must be true or false")
            clean[k] = v
        with self._lock:
            p = self._people.setdefault(uid, {})
            p["settings"] = {**(p.get("settings") or {}), **clean}
            self._save()
        return self.public(uid)["settings"]


# -- the proxy ------------------------------------------------------------------------------------------------------


@dataclass
class _Wark:
    uid: str
    purl: str  # URL-encoded, pinned inside the volume
    size: int
    csize: int
    lengths: dict[str, set[int]] = field(default_factory=dict)  # chunk id -> the length(s) of the chunk(s) with that id
    at: float = 0.0
    sent: bool = False  # chunks went through the bridge for this file (so "complete" now means it was uploaded)


class _Body:
    """The browser's request body, streamed to copyparty in 1 MiB pieces; requests sends Content-Length from len()."""

    def __init__(self, rfile, length: int):
        self._rfile = rfile
        self._left = length
        self._len = length
        self.short = False

    def __len__(self) -> int:
        return self._len

    def __iter__(self) -> Iterator[bytes]:
        while self._left > 0:
            # read1: pass on whatever has arrived, so a slow phone link never leaves copyparty waiting for a full MiB
            reader = getattr(self._rfile, "read1", self._rfile.read)
            piece = reader(min(STREAM_SLICE, self._left))
            if not piece:
                self.short = True
                raise OSError("the browser stopped sending the chunk")
            self._left -= len(piece)
            yield piece


class UploadProxy:
    def __init__(self, base_url: str, store: UploadStore, verify_tls: bool = True, session: requests.Session | None = None,
                 clock: Callable[[], float] = time.monotonic, timeout: tuple[float, float] = (5.0, 120.0),
                 receipts=None, identity: CopypartyIdentity | None = None,
                 volume_of: Callable[[str], str | None] | None = None):
        self.identity = identity  # names the person to copyparty, when set up (else their saved password)
        self.volume_of = volume_of  # uid -> the person's volume, from their bridge record (only when naming the person)
        self.base_url = base_url.rstrip("/")
        self.store = store
        self.receipts = receipts  # upload_receipts.Receipts: written when copyparty confirms a file complete
        self.verify_tls = verify_tls
        self.http = session or requests.Session()
        self.http.trust_env = False  # never route copyparty calls through a proxy from the environment
        self.clock = clock
        self.timeout = timeout
        self.guard = Guard(clock)
        self._warks: dict[tuple[str, str], _Wark] = {}
        self._lock = threading.Lock()
        self._inflight: dict[str, int] = {}
        self.stats = {"chunks": 0, "bytes": 0, "handshakes": 0, "failures": 0, "files": 0}
        self._recent: list[tuple[float, str, int]] = []  # (time, uid, bytes) of chunks in the last minute
        self.event: Callable[[str, str], None] | None = None  # (level, message) -> MQTT event; set by __main__

    def _say(self, level: str, msg: str) -> None:
        if self.event is not None:
            try:
                self.event(level, msg)
            except Exception:  # noqa: BLE001 - a status message never breaks an upload
                log.debug("upload event failed", exc_info=True)

    def identity_active(self) -> bool:
        """True when the bridge is set up to name the person to copyparty. Stays true when the key can't be read: then
        uploads pause, they never fall back to passwords saved earlier."""
        return self.identity is not None

    def volume_for(self, uid: str) -> str:
        """The person's volume ('' = unknown). Naming the person: from their bridge record only; else the saved one."""
        if self.identity_active():
            return (self.volume_of(uid) if self.volume_of else None) or ""
        return self.store.public(uid)["volume"]

    def summary(self) -> dict:
        """Counts only (MQTT state/uploads): who is uploading right now, how fast, how it went since the start."""
        now = self.clock()
        with self._lock:
            self._recent = [r for r in self._recent if now - r[0] < 60]
            people = len({r[1] for r in self._recent})
            rate = sum(r[2] for r in self._recent) / 60
        return {"people_uploading": people, "bytes_per_s": int(rate), "files_confirmed": self.stats["files"],
                "chunks": self.stats["chunks"], "bytes": self.stats["bytes"], "failures": self.stats["failures"],
                "needs_password": 0 if self.identity_active() else len(self.guard._blocked),
                "identity_login": self.identity_active(), "identity_refused": bool(self.identity and self.identity.refused)}

    # -- plumbing -----------------------------------------------------------------------------------------------

    def _headers(self, cp_user: str, password: str | None, ip: str, extra: dict | None = None) -> dict:
        """password None = name the person instead (see CopypartyIdentity)."""
        h = {"X-Forwarded-For": ip, "Accept": "application/json"}
        if password is None:
            key = self.identity.key() if self.identity else None
            if key is None:
                raise self._no_key()
            h[self.identity.user_header] = cp_user
            h[key] = "1"
        elif cp_user:
            h["Authorization"] = "Basic " + base64.b64encode(f"{cp_user}:{password}".encode()).decode()
        else:
            h["PW"] = password
        h.update(extra or {})
        return h

    @staticmethod
    def _no_key(detail: str = "the identity key file can't be read") -> UploadError:
        return UploadError(503, "guard", "Uploads are paused: the bridge can't sign in to copyparty. Whoever runs copyparty "
                           "needs to fix it; the upload carries on by itself after that.", detail=detail,
                           extra={"retry_after": 300})

    def _login(self, uid: str) -> tuple[str, str | None, str]:
        if self.identity is not None:
            return self._named_login(uid)
        why = self.guard.blocked(uid)
        if why:
            raise UploadError(401, "needs_password", "copyparty refused your saved login. Enter your copyparty password again.",
                              detail=why)
        login = self.store.login_of(uid)
        if login is None:
            raise UploadError(401, "needs_password", "Enter your copyparty password to upload.")
        wait = self.guard.paused_for(uid)
        if wait:
            raise UploadError(429, "guard", f"Uploads paused for {wait} s: copyparty refused several requests in a row, "
                              "and more would get this address banned for a day.", extra={"retry_after": wait})
        return login

    def _named_login(self, uid: str) -> tuple[str, None, str]:
        if self.identity.key() is None:
            raise self._no_key()
        if self.identity.refused:
            raise self._no_key(self.identity.refused)
        vol = self.volume_of(uid) if self.volume_of else None
        if not vol:
            raise UploadError(403, "no_volume", "The bridge can't tell which copyparty folder is yours (it needs a folder "
                              "named <your name>-<your Immich id>). Ask whoever runs the bridge.")
        wait = self.guard.paused_for(uid)
        if wait:
            raise UploadError(429, "guard", f"Uploads paused for {wait} s: copyparty refused several requests in a row, "
                              "and more would get this address banned for a day.", extra={"retry_after": wait})
        vol = clean_volume(vol)
        return vol.strip("/"), None, vol

    def _send(self, method: str, url: str, **kw) -> requests.Response:
        try:
            return self.http.request(method, url, verify=self.verify_tls, timeout=self.timeout, allow_redirects=False, **kw)
        except requests.exceptions.SSLError as ex:
            raise UploadError(502, "tls", "Certificate problem between the bridge and copyparty.", detail=type(ex).__name__)
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as ex:
            raise UploadError(504, "timeout", "copyparty did not answer in time. The upload will retry.", detail=type(ex).__name__)
        except requests.RequestException as ex:
            raise UploadError(502, "unreachable", "The bridge can't reach copyparty right now. The upload will retry.",
                              detail=type(ex).__name__)

    def _key_works(self, uid: str, ip: str) -> bool | None:
        """After a 403 on a write: copyparty answers a wrong key with 401 on a listing but 403 on a POST. One
        listing of the person's volume (sent for the same client address, so any ban still lands on that client)
        tells which: True = the key is fine, False = copyparty did not take it, None = can't tell."""
        vol = self.volume_of(uid) if self.volume_of else None
        if not vol or not ip:
            return None
        user = clean_volume(vol).strip("/")
        try:
            r = self.http.request("GET", self.base_url + url_path(clean_volume(vol), []) + "?ls", verify=self.verify_tls,
                                  timeout=self.timeout, allow_redirects=False, headers=self._headers(user, None, ip))
        except (requests.RequestException, UploadError):
            return None
        if r.status_code == 401:
            return False
        if r.status_code == 200:
            try:
                return str(r.json().get("acct") or "") == user
            except ValueError:
                return None
        return None

    def _refusal(self, uid: str, resp: requests.Response, where: str, ip: str = "") -> UploadError:
        """Maps a non-success copyparty answer, counting it against the guards. Auth refusals block the person."""
        self.stats["failures"] += 1
        code = resp.status_code
        text = (resp.text or "")[:2000]
        if code == 503 and where == "handshake" and "server busy" in text:
            return UploadError(409, "busy", "copyparty is busy for a moment. It will be tried again shortly.",
                               detail="HTTP 503 server busy", extra={"retry_after": 10})
        if code in (401, 403) and self.identity_active():
            if code == 403 and self._key_works(uid, ip) is False:
                code = 401
            if code == 401:
                self.identity.refuse(f"HTTP 401 at {where}")
                self._say("warn", "copyparty refused the bridge's identity key; all browser uploads paused until its key file changes")
                log.warning("copyparty refused the bridge's identity key (HTTP 401 at %s): all browser uploads paused", where)
                return self._no_key(f"HTTP 401 at {where}")
            self.guard.refused(uid)
            log.warning("copyparty answered 403 for %s at %s (no write permission there, or this address is banned)", uid, where)
            return UploadError(403, "forbidden", "copyparty refused this (403): your copyparty account may not write there, "
                               "or this device is blocked for up to 24 hours after too many refused requests. Ask "
                               "whoever runs copyparty.", detail=f"HTTP 403 at {where}")
        if code in (401, 403):
            self.guard.block(uid, f"HTTP {code} at {where}")
            self._say("warn", f"copyparty refused {uid}'s login; their browser uploads stopped until they enter the password again")
            log.warning("copyparty refused %s's login (HTTP %d at %s): their uploads stop until a new password is saved",
                        uid, code, where)
            if code == 403:
                # live copyparty: a wrong password answers 401; 403 = no write access here, or this device's address
                # is banned (for 24 h, after several wrong passwords), which also answers 403 to everything
                return UploadError(401, "needs_password", "copyparty refused this (403): your login can't write here, "
                                   "or this device is blocked for up to 24 hours after several wrong passwords. Enter "
                                   "your copyparty password again later, or ask whoever runs copyparty.",
                                   detail=f"HTTP {code} at {where}")
            return UploadError(401, "needs_password", "copyparty refused your login. Enter your copyparty password "
                               "again.", detail=f"HTTP {code} at {where}")
        if code == 404:
            self.guard.refused(uid, notfound=True)
            return UploadError(404, "notFound", "That folder was not found on copyparty.", detail=f"HTTP 404 at {where}")
        self.guard.refused(uid)
        if code == 422:
            if "source file busy" in text:
                return UploadError(409, "busy", "copyparty is still finishing this file. It will be tried again shortly.",
                                   detail="HTTP 422 source file busy", extra={"retry_after": 30})
            marker = "please resume uploading here instead:\n"
            where_partial = None
            i = text.find(marker)
            if i >= 0:
                where_partial = text[i + len(marker):].split("\n", 1)[0].strip() or None
            return UploadError(409, "stalePartial",
                               "A stale, unfinished upload of this file already exists on copyparty"
                               + (f" at {where_partial}" if where_partial else "")
                               + ". copyparty will not accept a fresh upload over it.",
                               detail="HTTP 422", extra={"partial_at": where_partial} if where_partial else None)
        if code >= 500:
            return UploadError(502, "server", f"copyparty had a problem (HTTP {code}). Try again later.", detail=f"HTTP {code} at {where}")
        first = text.strip().split("\n", 1)[0][:200]
        return UploadError(502, "other", f"copyparty refused the request (HTTP {code}).", detail=first)

    # -- the calls ----------------------------------------------------------------------------------------------

    def save_login(self, uid: str, ip: str, cp_user: str, password: Any, volume: str) -> dict:
        """Checks a copyparty password with ONE `?ls` of the person's own volume, then saves it (write-only)."""
        if self.identity_active():
            raise UploadError(409, "not_needed", "No copyparty password is needed: the bridge tells copyparty who you are.")
        if not isinstance(password, str) or not password or len(password) > 512:
            raise _invalid("send the copyparty password")
        volume = clean_volume(volume)
        if cp_user and not re.match(r"^[A-Za-z0-9._@-]{1,64}$", cp_user):
            raise _invalid("copyparty user name has characters copyparty logins never have")
        wait = self.guard.login_allowed(uid, ip)
        if wait:
            raise UploadError(429, "guard", f"Too many wrong copyparty passwords. Try again in {wait // 60 + 1} min "
                              "(copyparty bans an address for a day after a few more).", extra={"retry_after": wait})
        resp = self._send("GET", self.base_url + url_path(volume, []) + "?ls",
                          headers=self._headers(cp_user, password, ip))
        if resp.status_code in (401, 403):
            self.guard.login_failed(uid, ip)
            if resp.status_code == 403:
                raise UploadError(401, "auth", "copyparty did not accept that login (403): a wrong password, or this "
                                  "device is blocked for up to 24 hours after several wrong ones. Wait before trying "
                                  "again.", detail="HTTP 403")
            raise UploadError(401, "auth", "copyparty did not accept that password.", detail=f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise self._refusal(uid, resp, "login check")
        try:
            perms = resp.json().get("perms") or []
        except ValueError:
            perms = []
        if "write" not in perms:
            raise UploadError(403, "auth", "That copyparty login can't write to your upload folder.",
                              detail="perms: " + ",".join(map(str, perms))[:100])
        self.store.save_login(uid, cp_user, password, volume)
        self.guard.unblock(uid)
        log.info("copyparty upload login saved for %s", uid)
        return self.store.public(uid)

    def ls(self, uid: str, ip: str, folder: Any) -> dict:
        parts = clean_folder(folder)
        cp_user, password, volume = self._login(uid)
        resp = self._send("GET", self.base_url + url_path(volume, parts) + "?ls", headers=self._headers(cp_user, password, ip))
        if resp.status_code == 404:
            return {"folder": "/".join(parts), "exists": False, "files": [], "dirs": []}
        if resp.status_code != 200:
            raise self._refusal(uid, resp, "list", ip)
        try:
            body = resp.json()
        except ValueError:
            raise UploadError(502, "server", "copyparty sent a listing the bridge could not read")
        files: dict[str, dict] = {}
        partials: set[str] = set()
        for f in body.get("files") or []:
            name = urllib.parse.unquote(str(f.get("href") or ""))
            if not name or "/" in name:
                continue
            if name.endswith(".PARTIAL"):
                partials.add(name[: -len(".PARTIAL")])
                continue
            files[name] = {"name": name, "size": int(f.get("sz") or 0), "mtime": int(f.get("ts") or 0)}
        for name in partials:
            files.setdefault(name, {"name": name, "size": 0, "mtime": 0})
        out = []
        for name, f in sorted(files.items()):
            f["partial"] = name in partials  # a final file with a .PARTIAL next to it is still in progress
            out.append(f)
        dirs = sorted(urllib.parse.unquote(str(d.get("href") or "")).rstrip("/") for d in body.get("dirs") or [])
        return {"folder": "/".join(parts), "exists": True, "files": out, "dirs": [d for d in dirs if d and "/" not in d]}

    def handshake(self, uid: str, ip: str, body: Any) -> dict:
        if not isinstance(body, dict):
            raise _invalid("send {folder, name, size, lmod, hash}")
        parts = clean_folder(body.get("folder"))
        name = clean_name(body.get("name"))
        size, lmod, hashes = body.get("size"), body.get("lmod"), body.get("hash")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_FILE_SIZE:
            raise _invalid("size must be a whole number of bytes")
        if not isinstance(lmod, int) or isinstance(lmod, bool) or not 0 <= lmod < 1 << 40:
            raise _invalid("lmod must be whole seconds")
        n = chunk_count(size)
        if not isinstance(hashes, list) or len(hashes) != n or n > MAX_CHUNKS:
            raise _invalid(f"hash must list {n} chunk ids for {size} bytes")
        if not all(isinstance(h, str) and CHUNK_ID_RE.match(h) for h in hashes):
            raise _invalid("hash has an entry that is not an up2k chunk id")
        cp_user, password, volume = self._login(uid)
        payload = json.dumps({"name": name, "size": size, "lmod": lmod, "hash": hashes})
        for again in range(BUSY_TRIES):
            resp = self._send("POST", self.base_url + url_path(volume, parts), data=payload.encode(),
                              headers=self._headers(cp_user, password, ip, {"Content-Type": "application/json"}))
            # copyparty reloads itself for a moment the first time it is told about a person after a restart
            if resp.status_code != 503 or "server busy" not in (resp.text or "") or again == BUSY_TRIES - 1:
                break
            time.sleep(BUSY_WAIT_S)
        self.stats["handshakes"] += 1
        if resp.status_code != 200:
            raise self._refusal(uid, resp, "handshake", ip)
        try:
            ans = resp.json()
            wark = str(ans["wark"])
        except (ValueError, KeyError, TypeError):
            raise UploadError(502, "server", "copyparty's handshake answer could not be read")
        purl = pinned_purl(ans.get("purl") or url_path(volume, parts), volume)
        needed = [str(h) for h in (ans.get("hash") or [])]
        csize = up2k_chunksize(size)
        lengths: dict[str, set[int]] = {}
        for i, h in enumerate(hashes):
            lengths.setdefault(h, set()).add(min(csize, size - i * csize))
        unmatched = [h for h in needed if h not in lengths]
        with self._lock:
            now = self.clock()
            for key in [k for k, w in self._warks.items() if now - w.at > WARK_TTL_S]:
                del self._warks[key]
            sent_before = getattr(self._warks.get((uid, wark)), "sent", False)
            self._warks[(uid, wark)] = _Wark(uid=uid, purl=purl, size=size, csize=csize, lengths=lengths, at=now, sent=sent_before)
        if unmatched:
            log.warning("copyparty asked %s for %d chunk ids the page did not send (%s)", uid, len(unmatched), name)
        out = {"wark": wark, "need": needed, "unmatched": unmatched, "chunk_size": csize,
               "complete": not needed, "sprs": ans.get("sprs"), "name": str(ans.get("name") or name)}
        if not needed:
            self.stats["files"] += 1
            if sent_before:
                with self._lock:
                    self._warks[(uid, wark)].sent = False  # announced once; picking it again is not another upload
                self._say("info", f"{uid} uploaded {name} ({size // (1 << 20)} MiB) from the browser")
        if not needed and self.receipts is not None:
            # fullyConfirmed: copyparty needs nothing and holds exactly these chunk ids. The bridge's own record.
            local_path, device, mtime_ms = body.get("local_path"), body.get("device"), body.get("mtime_ms")
            vpath = volume.rstrip("/") + "/" + "/".join(parts + [str(ans.get("name") or name)])
            out["receipt"] = self.receipts.confirmed(
                uid, vpath, str(ans.get("name") or name), size, wark, hashes, csize,
                local_path=local_path if isinstance(local_path, str) else "",
                device=device if isinstance(device, str) else "",
                mtime_ms=mtime_ms if isinstance(mtime_ms, int) and not isinstance(mtime_ms, bool) else None)
        return out

    def chunk(self, uid: str, ip: str, wark: Any, chash: Any, length: int, rfile) -> dict:
        """Streams one chunk to copyparty. The caller must close the connection when this raises before reading
        the body (UploadError.extra['unread'] is True then)."""

        def refuse(err: UploadError) -> UploadError:
            err.extra.setdefault("unread", True)
            return err

        if not isinstance(wark, str) or not re.match(r"^[A-Za-z0-9_-]{16,128}$", wark):
            raise refuse(_invalid("X-Up2k-Wark is missing or malformed"))
        if not isinstance(chash, str) or not CHUNK_ID_RE.match(chash):
            raise refuse(_invalid("X-Up2k-Hash is missing or malformed"))
        with self._lock:
            w = self._warks.get((uid, wark))
        if w is None:
            raise refuse(UploadError(409, "rehandshake", "The bridge has no handshake for this file; handshake again."))
        allowed = w.lengths.get(chash)
        if not allowed:
            raise refuse(_invalid("that chunk id is not part of this file"))
        if length not in allowed or length > w.csize + CHUNK_SLACK:
            raise refuse(_invalid(f"chunk length {length} does not match this file's chunk size"))
        try:
            cp_user, password, _volume = self._login(uid)
        except UploadError as ex:
            raise refuse(ex)
        with self._lock:
            if self._inflight.get(uid, 0) >= MAX_PARALLEL_CHUNKS:
                raise refuse(UploadError(429, "guard", "Too many chunks at once.", extra={"retry_after": 2}))
            self._inflight[uid] = self._inflight.get(uid, 0) + 1
        body = _Body(rfile, length)
        try:
            resp = self._send("POST", self.base_url + w.purl, data=body, headers=self._headers(
                cp_user, password, ip, {"Content-Type": "application/octet-stream", "X-Up2k-Wark": wark, "X-Up2k-Hash": chash}))
        except UploadError as ex:
            if body.short:
                ex = UploadError(400, "aborted", "The page stopped sending this chunk.")
            ex.extra["unread"] = body._left > 0
            raise ex
        finally:
            with self._lock:
                self._inflight[uid] -= 1
        if resp.status_code != 200 or not (resp.text or "").startswith("thank"):
            err = self._refusal(uid, resp, "chunk", ip) if resp.status_code != 200 else UploadError(
                502, "server", "copyparty did not confirm the chunk", detail=(resp.text or "")[:100])
            err.extra["unread"] = body._left > 0
            raise err
        with self._lock:
            w.at = self.clock()
            w.sent = True
            self._recent.append((w.at, uid, length))
        self.stats["chunks"] += 1
        self.stats["bytes"] += length
        return {"ok": True}

    def forget(self, uid: str) -> None:
        """Signing out of copyparty on the page: the saved password is removed."""
        self.store.forget_login(uid)
        self.guard.unblock(uid)
