"""HTTP routes for browser uploads (sign-in, copyparty login, up2k proxy). server.py hands /api/session and
/api/upload/* here; everything else about the page stays in server.py.

Who is uploading:
- a person signed in on the page with their Immich account: header X-Immich-Token (their Immich access token, which
  the bridge never stores) -> the bridge user mapped to that Immich id (as /status/me does). Only ever themselves.
- the admin with the bridge token (X-Bridge-Token) + `user` = the person chosen in the switcher.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
from typing import Any, Callable

import requests

from .upload_plan import Planner, PlanError, place_names_from, places_on_day_from
from .upload_proxy import UploadError, UploadProxy, client_ip, from_proxy

log = logging.getLogger(__name__)

SIGNIN_WINDOW_S, SIGNIN_LIMIT = 900, 5  # wrong Immich passwords per client address
MAX_PLAN_BODY = 32 << 20
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
PAGES = {"/upload": ("upload.html", "text/html; charset=utf-8"), "/upload/": ("upload.html", "text/html; charset=utf-8"),
         "/upload/app.js": ("upload.js", "text/javascript; charset=utf-8"),
         "/upload/worker.js": ("upload-worker.js", "text/javascript; charset=utf-8")}  # a plan round carries photo headers and trailer pieces (base64)


class PersonImmich:
    """The person's own view of Immich for plan look-ups: their sign-in token, or (admin) their API key."""

    def __init__(self, base_url: str, verify_tls: bool, token: str = "", api_key: str = ""):
        self.base = base_url.rstrip("/")
        self.verify = verify_tls
        self.headers = {"Accept": "application/json"}
        if token:
            self.headers["x-immich-user-token"] = token
        else:
            self.headers["x-api-key"] = api_key

    def search_metadata(self, body: dict) -> dict:
        r = requests.post(self.base + "/api/search/metadata", json=body, headers=self.headers, timeout=10, verify=self.verify)
        r.raise_for_status()
        return r.json()

    def reverse_geocode(self, lat: float, lon: float) -> list[dict]:
        r = requests.get(self.base + "/api/map/reverse-geocode", params={"lat": lat, "lon": lon}, headers=self.headers,
                         timeout=10, verify=self.verify)
        r.raise_for_status()
        out = r.json()
        return out if isinstance(out, list) else []


class SignInGuard:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    def wait(self, ip: str) -> int:
        with self._lock:
            now = self._clock()
            times = [t for t in self._fails.get(ip, []) if now - t < SIGNIN_WINDOW_S]
            self._fails[ip] = times
            return int(SIGNIN_WINDOW_S - (now - times[0])) + 1 if len(times) >= SIGNIN_LIMIT else 0

    def failed(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(self._clock())


class UploadRoutes:
    def __init__(self, proxy: UploadProxy | None, immich_url: Callable[[], str], verify_tls: Callable[[], bool],
                 trusted: list, describe: Callable[[str], dict | None], api_key_of: Callable[[str], str] | None = None,
                 planner: Planner | None = None, status_of: Callable[[str, str, int], dict] | None = None,
                 house_signin: Callable[[], bool] = lambda: False, house_person: Callable[[str], str | None] | None = None,
                 problems=None):
        self.proxy = proxy
        self.status_of = status_of  # (uid, path inside the volume, size) -> {"stage", "detail", "immich_type"}
        self.api_key_of = api_key_of
        self.planner = planner or Planner()
        self.immich_url = immich_url
        self.verify_tls = verify_tls
        self.trusted = trusted
        self.describe = describe
        self.signin = SignInGuard()
        self.problems = problems  # upload_problems.UploadProblems: refusals by kind, for the nightly review
        self._house_on = house_signin
        self.house_person = house_person  # signed-in house email -> bridge user, or None

    # -- helpers ------------------------------------------------------------------------------------------------

    def ip_of(self, h) -> str:
        return client_ip(h.client_address[0], h.headers.get("X-Forwarded-For"), self.trusted)

    def _secure(self, h) -> bool:
        """The page only sends passwords over https (Caddy sets X-Forwarded-Proto) or from this machine."""
        peer = h.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            return True
        return h.headers.get("X-Forwarded-Proto", "") == "https" and self.ip_of(h) != peer

    def house_signin(self) -> bool:
        """The sign-in proxy says who the person is. Needs a known proxy: without one its header can't be believed."""
        return bool(self._house_on() and self.trusted and self.house_person)

    def _house_caller(self, h) -> str | None:
        """The bridge user the sign-in proxy vouches for. Its Remote-Email counts only when the connection itself comes
        from that proxy, and only with the page's own X-Upload-Page header: another site can make a signed-in browser
        send a request here, but not with that header (it needs a CORS permission the bridge never gives)."""
        emails = h.headers.get_all("Remote-Email") or []
        if not from_proxy(h.client_address[0], self.trusted) or len(emails) != 1 or not emails[0].strip():
            self._refuse(h, 401, {"error": "Open this page on the bridge's https address, through the home sign-in.", "kind": "house"})
            return None
        if h.headers.get("X-Upload-Page") != "1":
            self._refuse(h, 403, {"error": "only the upload page itself may do this", "kind": "house"})
            return None
        uid = self.house_person(emails[0].strip())
        if uid is None or self.describe(uid) is None:
            self._refuse(h, 403, {"error": "You are signed in, but this home account is not set up for uploads here (or is switched "
                               "off). Ask whoever runs the bridge.", "kind": "not_person"})
            return None
        return uid

    def _caller(self, h, query: dict, body: dict | None) -> str | None:
        """The bridge user the request is for; sends the error itself and returns None."""
        if self.house_signin() and not h.headers.get("X-Bridge-Token") and not h.headers.get("X-Immich-Token"):
            return self._house_caller(h)
        if h.headers.get("X-Immich-Token") and not h.headers.get("X-Bridge-Token"):
            got = h._immich_caller()
            return None if got is None else got[0]
        if not h._require_api():
            return None
        target = (body or {}).get("user") if body else None
        if target is None:
            target = (query.get("user") or [None])[0]
        if not isinstance(target, str) or not target:
            h._send_json(400, {"error": "choose a person (user) to upload for", "kind": "invalid"})
            return None
        if self.describe(target) is None:
            h._send_json(404, {"error": "no such person", "kind": "invalid"})
            return None
        return target

    def _note(self, kind: str) -> None:
        if self.problems is not None:
            self.problems.note(kind)

    def _refuse(self, h, status: int, answer: dict) -> None:
        """A sign-in that did not work (Immich password, or the sign-in proxy's word for who it is)."""
        self._note("signin_" + str(answer.get("kind") or "other"))
        h._send_json(status, answer)

    def _fail(self, h, ex: UploadError) -> None:
        self._note(ex.kind)
        payload = ex.payload()
        unread = payload.pop("unread", False)
        if unread:
            h.close_connection = True  # the chunk body was not read; never parse it as the next request
        extra = {"Retry-After": str(payload["retry_after"])} if "retry_after" in payload else None
        if extra:
            body = json.dumps(payload).encode()
            h._send_bytes(ex.status, body, "application/json", extra)
        else:
            h._send_json(ex.status, payload)

    def _defaults(self, uid: str) -> tuple[str, str]:
        """(copyparty user, volume) to suggest: the person's first copyparty login, else their first name."""
        d = self.describe(uid) or {}
        logins = d.get("cp_logins") or []
        user = logins[0] if logins else str(d.get("name") or uid).split(" ")[0].lower()
        return user, "/" + user

    def _me(self, uid: str) -> dict:
        pub = self.proxy.store.public(uid)
        d = self.describe(uid) or {}
        if self.proxy.identity_active():
            vol = self.proxy.volume_for(uid)
            return {"user": uid, "name": d.get("name", ""), "cp_user": "", "volume": vol, "password_set": False,
                    "needs_password": False, "identity_login": True, "no_volume": not vol, "settings": pub["settings"]}
        user, volume = self._defaults(uid)
        return {
            "user": uid,
            "name": d.get("name", ""),
            "cp_user": pub["cp_user"] or user,
            "volume": pub["volume"] or volume,
            "password_set": pub["password_set"],
            "needs_password": bool(self.proxy.guard.blocked(uid)) or not pub["password_set"],
            "settings": pub["settings"],
        }

    # -- dispatch -----------------------------------------------------------------------------------------------

    def handle(self, h, method: str, route: str, query: dict) -> bool:
        """True when the route was ours (the answer has been sent)."""
        if route == "/api/session":
            if method == "POST":
                self._session_post(h)
            elif method == "DELETE":
                self._session_delete(h)
            else:
                h._send_json(405, {"error": "use POST or DELETE"})
            return True
        if method == "GET" and route in PAGES:
            name, ctype = PAGES[route]
            with open(os.path.join(WEB_DIR, name), "rb") as fh:
                body = fh.read()
            h._send_bytes(200, body, ctype, {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})
            return True
        if method == "POST" and route == "/upload/share":
            # only reached when the service worker did not catch the share (first visit, or the app not installed yet)
            h.close_connection = True
            h.send_response(303)
            h.send_header("Location", "/upload?share=lost")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return True
        if not route.startswith("/api/upload/") and route != "/api/upload":
            return False
        if route == "/api/upload/mode" and method == "GET":
            h._send_json(200, {"signin": "house" if self.house_signin() else "immich"})
            return True
        if self.proxy is None:
            h._send_json(503, {"error": "uploads are switched off on this bridge (COPYPARTY_URL is not set)", "kind": "off"})
            return True
        try:
            if route == "/api/upload/me" and method == "GET":
                uid = self._caller(h, query, None)
                if uid:
                    h._send_json(200, self._me(uid))
            elif route == "/api/upload/login" and method == "POST":
                self._login(h, query)
            elif route == "/api/upload/login" and method == "DELETE":
                uid = self._caller(h, query, None)
                if uid:
                    self.proxy.forget(uid)
                    h._send_json(200, self._me(uid))
            elif route == "/api/upload/settings" and method in ("PUT", "POST"):
                body = h._read_json_body()
                if body is None:
                    return True
                uid = self._caller(h, query, body)
                if uid:
                    self.proxy.store.update_settings(uid, {k: v for k, v in body.items() if k != "user"})
                    h._send_json(200, self._me(uid))
            elif route == "/api/upload/ls" and method == "GET":
                uid = self._caller(h, query, None)
                if uid:
                    folder = (query.get("folder") or [""])[0]
                    h._send_json(200, self.proxy.ls(uid, self.ip_of(h), folder))
            elif route == "/api/upload/handshake" and method == "POST":
                body = h._read_json_body()
                if body is None:
                    return True
                uid = self._caller(h, query, body)
                if uid:
                    h._send_json(200, self.proxy.handshake(uid, self.ip_of(h), body))
            elif route == "/api/upload/chunk" and method == "POST":
                self._chunk(h, query)
            elif route == "/api/upload/plan" and method == "POST":
                self._plan(h, query)
            elif route == "/api/upload/status" and method == "POST":
                body = h._read_json_body()
                if body is None:
                    return True
                uid = self._caller(h, query, body)
                if uid:
                    h._send_json(200, {"files": self._status(uid, body.get("ids"))})
            elif route == "/api/upload/receipts" and method == "GET":
                uid = self._caller(h, query, None)
                if uid:
                    pending = (query.get("pending") or ["0"])[0] in ("1", "true", "yes")
                    h._send_json(200, {"receipts": self._receipts().list(uid, pending_only=pending)})
            elif route == "/api/upload/receipts" and method == "POST":
                body = h._read_json_body()
                if body is None:
                    return True
                uid = self._caller(h, query, body)
                if uid:
                    try:
                        rec = self._receipts().mark(uid, body.get("id"), body.get("chunk_hashes"),
                                                    body.get("source_checked"), body.get("source_deleted"))
                    except LookupError as ex:
                        raise UploadError(404, "invalid", str(ex))
                    except ValueError as ex:
                        raise UploadError(409, "mismatch", str(ex))
                    rec.pop("chunk_hashes", None)
                    h._send_json(200, rec)
            else:
                h._send_json(404, {"error": "unknown upload route"})
        except UploadError as ex:
            self._fail(h, ex)
        return True

    # -- routes -------------------------------------------------------------------------------------------------

    def _session_post(self, h) -> None:
        """Immich sign-in on the page: email + password -> Immich /api/auth/login -> the access token, to the page.
        The bridge never stores the password or the token."""
        if self.house_signin():
            h.close_connection = True  # the body (a password) is not read
            h._send_json(409, {"error": "Sign in with the home sign-in; no Immich password is needed here.", "kind": "not_needed"})
            return
        ip = self.ip_of(h)
        if not self._secure(h):
            self._refuse(h, 403, {"error": "sign in on the bridge's https address", "kind": "insecure"})
            return
        wait = self.signin.wait(ip)
        if wait:
            self._refuse(h, 429, {"error": f"Too many wrong passwords. Try again in {wait // 60 + 1} min.", "kind": "guard",
                               "retry_after": wait})
            return
        body = h._read_json_body()
        if body is None:
            return
        email, password = body.get("email"), body.get("password")
        if not isinstance(email, str) or not isinstance(password, str) or not email.strip() or not password:
            h._send_json(400, {"error": "send your Immich email and password", "kind": "invalid"})
            return
        try:
            resp = requests.post(self.immich_url().rstrip("/") + "/api/auth/login", timeout=15, verify=self.verify_tls(),
                                 json={"email": email.strip(), "password": password}, headers={"Accept": "application/json"})
        except requests.RequestException:
            self._refuse(h, 503, {"error": "Immich can't be reached right now", "kind": "unreachable"})
            return
        if resp.status_code in (400, 401, 403):
            self.signin.failed(ip)
            time.sleep(0.4)
            self._refuse(h, 401, {"error": "Immich did not accept that email and password. Accounts that sign in "
                               "through another service (OAuth) have no password here.", "kind": "auth"})
            return
        if resp.status_code not in (200, 201):
            self._refuse(h, 502, {"error": f"Immich answered HTTP {resp.status_code}", "kind": "server"})
            return
        try:
            token = str(resp.json()["accessToken"])
        except (ValueError, KeyError, TypeError):
            self._refuse(h, 502, {"error": "Immich's sign-in answer could not be read", "kind": "server"})
            return
        # Who is it, as a bridge person? Same mapping as /status/me.
        got = h._immich_caller(token)
        if got is None:
            self._logout(token)  # a valid Immich account that is not a bridge person: don't leave a session behind
            return
        uid, who = got
        log.info("signed in on the page: %s", uid)
        h._send_json(200, {"token": token, "user": uid, "name": (self.describe(uid) or {}).get("name") or who.get("name", "")})

    def _logout(self, token: str) -> None:
        try:
            requests.post(self.immich_url().rstrip("/") + "/api/auth/logout", timeout=10, verify=self.verify_tls(),
                          headers={"x-immich-user-token": token, "Accept": "application/json"})
        except requests.RequestException:
            pass

    def _session_delete(self, h) -> None:
        token = h.headers.get("X-Immich-Token", "").strip()
        if not token:
            h._send_json(400, {"error": "no token"})
            return
        self._logout(token)
        h._send_json(200, {"signed_out": True})

    def _login(self, h, query: dict) -> None:
        if not self._secure(h):
            h._send_json(403, {"error": "enter passwords only on the bridge's https address", "kind": "insecure"})
            return
        body = h._read_json_body()
        if body is None:
            return
        uid = self._caller(h, query, body)
        if not uid:
            return
        if self.proxy.identity_active():
            raise UploadError(409, "not_needed", "No copyparty password is needed: the bridge tells copyparty who you are.")
        user, volume = self._defaults(uid)
        cp_user = body.get("cp_user", user)
        vol = self.proxy.store.public(uid)["volume"] or volume  # never from the page
        if not isinstance(cp_user, str):
            raise UploadError(400, "invalid", "cp_user must be text")
        self.proxy.save_login(uid, self.ip_of(h), cp_user.strip(), body.get("password"), vol)
        h._send_json(200, self._me(uid))

    def _status(self, uid: str, ids) -> dict:
        """Per receipt: where the file is now. on_copyparty -> on_nas -> imported/duplicate (in Immich) -> corrected;
        or not_taken (Immich does not take the type: copyparty is its home) / failed with the reason."""
        if not isinstance(ids, list) or len(ids) > 2000 or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise UploadError(400, "invalid", "send up to 2000 receipt ids")
        out = {}
        for rid in ids:
            rec = self._receipts().get(uid, rid)
            if rec is None:
                continue
            vol = self.proxy.volume_for(uid) or "/"
            rel = rec["copyparty_url"][len(vol.rstrip("/")):].lstrip("/") if rec["copyparty_url"].startswith(vol.rstrip("/") + "/") else ""
            st = {"stage": "on_copyparty", "detail": "", "immich_type": True}
            if rel and self.status_of is not None:
                try:
                    st = self.status_of(uid, rel, rec["size_bytes"]) or st
                except Exception as ex:  # noqa: BLE001 - status is advisory; never fail the page for it
                    log.info("upload status for %s failed: %s", uid, ex)
            st["source_checked"] = bool(rec["source_checked"])
            st["source_deleted"] = bool(rec["source_deleted"])
            st["safe_to_delete"] = bool(rec["upload_confirmed"]) and (
                st["stage"] in ("imported", "duplicate", "corrected", "not_taken") or not st.get("immich_type", True))
            out[str(rid)] = st
        return out

    def _receipts(self):
        if self.proxy.receipts is None:
            raise UploadError(503, "off", "receipts are not kept on this bridge")
        return self.proxy.receipts

    def _plan(self, h, query: dict) -> None:
        length = h._clen()
        if length <= 0 or length > MAX_PLAN_BODY:
            h.close_connection = True
            raise UploadError(400, "invalid", "bad content length for a plan")
        try:
            body = json.loads(h.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise UploadError(400, "invalid", "invalid json")
        if not isinstance(body, dict):
            raise UploadError(400, "invalid", "expected a json object")
        uid = self._caller(h, query, body)
        if not uid:
            return
        token = h.headers.get("X-Immich-Token", "").strip() if not h.headers.get("X-Bridge-Token") else ""
        key = "" if token else (self.api_key_of(uid) if self.api_key_of else "")
        offset = body.get("utc_offset_min", 0)
        offset = offset if isinstance(offset, int) and not isinstance(offset, bool) and abs(offset) <= 18 * 60 else 0
        places_on_day = place_names = None
        if token or key:
            immich = PersonImmich(self.immich_url(), self.verify_tls(), token=token, api_key=key)
            places_on_day = places_on_day_from(immich, offset)
            place_names = place_names_from(immich.reverse_geocode)
        triggers = self.proxy.store.public(uid)["settings"]["trigger_extensions"]
        earlier = None
        if self.proxy.receipts is not None:
            vol = (self.proxy.volume_for(uid) or "").rstrip("/")

            def earlier(name: str, size: int):
                # the folder inside the person's own volume where this file was confirmed before ("" = the root)
                folder = self.proxy.receipts.folder_of(uid, name, size)
                if folder is None or not vol or not (folder == vol or folder.startswith(vol + "/")):
                    return None
                return folder[len(vol):].strip("/")
        try:
            h._send_json(200, self.planner.round(uid, body, triggers, places_on_day, place_names, earlier))
        except PlanError as ex:
            raise UploadError(400, "invalid", str(ex))

    def _chunk(self, h, query: dict) -> None:
        try:
            length = int(h.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            h.close_connection = True
            h._send_json(411, {"error": "Content-Length is required", "kind": "invalid"})
            return
        uid = self._caller(h, query, None)
        if not uid:
            h.close_connection = True
            return
        wark = h.headers.get("X-Up2k-Wark") or (query.get("wark") or [None])[0]
        chash = h.headers.get("X-Up2k-Hash") or (query.get("hash") or [None])[0]
        h._send_json(200, self.proxy.chunk(uid, self.ip_of(h), wark, chash, length, h.rfile))


def query_of(path: str) -> tuple[str, dict]:
    url = urllib.parse.urlparse(path)
    return url.path, urllib.parse.parse_qs(url.query)
