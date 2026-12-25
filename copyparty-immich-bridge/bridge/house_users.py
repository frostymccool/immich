"""Follow the household's accounts (kiai C-76): who may use the bridge is looked up at the house sign-in service.

An MQTT notice is only a hint; every change comes from a fresh HTTPS answer, so a forged or old notice grants nothing.
Nothing is ever deleted: a person who is removed or disabled there is switched off here (imports paused, no sign-in or
uploads) and keeps files, queue and settings. A new person shows as "needs setup" until they are added with their
Immich key. Matching is by email the first time, then by the service's own user id. If it cannot be asked, nothing changes.
Off unless `house_api_url` is set and the token file exists.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable

import requests

log = logging.getLogger("bridge.house")

EVERY_S = 900  # the full comparison, besides the notices
RETRY_S = 60


class HouseUsers:
    def __init__(self, path: str, token_path: str, url: Callable[[], str], group: Callable[[], str],
                 emails: Callable[[], dict[str, str]]):
        """path: where the links are kept; emails(): {bridge user id: Immich email} for everyone set up now."""
        self._path, self._token_path, self._url, self._group, self._emails = path, token_path, url, group, emails
        self._lock = threading.Lock()
        self.wake = threading.Event()
        self._people: dict[str, dict] = {}  # house id -> {"uid", "name", "email", "allowed"}
        self.last_ok = 0.0
        self.last_error = ""
        try:
            with open(path, encoding="utf-8") as fh:
                self._people = dict(json.load(fh)["people"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as ex:
            log.error("cannot read %s (%s); it is rebuilt at the next successful lookup", path, ex)

    def _token(self) -> str:
        try:
            with open(self._token_path, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""

    def active(self) -> bool:
        return bool(self._url() and self._token())

    def sync(self) -> bool:
        """One full comparison. False (and nothing changed) when the service could not give a usable answer."""
        if not self.active():
            return False
        try:
            resp = requests.get(self._url().rstrip("/") + "/users", timeout=10,
                                headers={"Authorization": "Bearer " + self._token()}, allow_redirects=False)
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            found = {str(u["id"]): u for u in resp.json()["users"]}
            if not found:  # never read an empty list as "remove everyone"
                raise ValueError("no users in the answer")
            group = self._group()
            emails = {(e or "").strip().lower(): uid for uid, e in self._emails().items() if e}
            with self._lock:
                people = {k: dict(v) for k, v in self._people.items()}
                for hid in set(found) | set(people):
                    u = found.get(hid)
                    ok = bool(u) and bool(u["enabled"]) and (not group or group in u["groups"])
                    p = people.get(hid) or {"uid": "", "name": "", "email": "", "allowed": False}
                    if u:
                        p.update(name=str(u.get("name") or u.get("username") or ""), email=str(u.get("email") or ""))
                    if p["allowed"] != ok:
                        log.warning("house account %s is now %s", hid, "allowed" if ok else "switched off")
                    p["allowed"] = ok
                    if not p["uid"]:
                        uid = emails.get(p["email"].strip().lower(), "")
                        if uid and uid not in {q["uid"] for q in people.values()}:
                            p["uid"] = uid
                            log.info("house account %s is bridge user %s", hid, uid)
                    people[hid] = p
                if people != self._people:
                    self._save(people)
                    self._people = people
            self.last_ok, self.last_error = time.time(), ""
            return True
        except (requests.RequestException, ValueError, KeyError, TypeError, OSError) as ex:
            self.last_error = str(ex)[:200]
            log.warning("house accounts could not be checked (nothing changed): %s", self.last_error)
            return False

    def _save(self, people: dict) -> None:
        tmp = self._path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"people": people}, fh)
        os.replace(tmp, self._path)

    # -- what the rest of the bridge asks ----------------------------------------------------------------------------

    def off(self, uid: str) -> bool:
        """This bridge user's house account is removed, disabled or outside the group."""
        with self._lock:
            mine = [p for p in self._people.values() if p["uid"] == uid]
        return bool(mine) and not any(p["allowed"] for p in mine)

    def person(self, email: str) -> str | None:
        """The bridge user for a signed-in house email, only when that account is currently allowed."""
        e = (email or "").strip().lower()
        with self._lock:
            return next((p["uid"] for p in self._people.values()
                         if e and p["uid"] and p["allowed"] and p["email"].strip().lower() == e), None)

    def describe(self) -> dict:
        """For the People tab (token holders only)."""
        known = set(self._emails())
        with self._lock:
            waiting = sorted(({"name": p["name"], "email": p["email"]} for p in self._people.values()
                              if p["allowed"] and p["uid"] not in known), key=lambda x: x["name"].lower())
            off = sorted({p["uid"] for p in self._people.values() if p["uid"] in known and not p["allowed"]})
            linked = sorted({p["uid"] for p in self._people.values() if p["uid"] in known})
        return {"on": self.active(), "waiting": waiting, "off": off, "linked": linked, "last_ok": self.last_ok,
                "error": self.last_error}

    def forget_link(self, uid: str) -> None:
        """A bridge user was removed: the house account goes back to waiting for setup."""
        with self._lock:
            people = {k: {**v, "uid": "" if v["uid"] == uid else v["uid"]} for k, v in self._people.items()}
            if people != self._people:
                self._save(people)
                self._people = people

    # -- the background loop -----------------------------------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            ok = self.sync()
            self.wake.wait(RETRY_S if (self.active() and not ok) else EVERY_S)
            if self.wake.is_set():
                self.wake.clear()
                stop.wait(5)  # several notices in a row make one lookup
