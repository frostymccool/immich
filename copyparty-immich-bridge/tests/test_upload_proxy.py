"""Browser uploads through the bridge: path pinning, client address, ban guards, and the up2k proxy against a REAL
copyparty (pip install copyparty==1.20.26; those tests are skipped without it)."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from bridge import upload_proxy as up
from bridge.upload_api import UploadRoutes
from bridge.upload_problems import UploadProblems
from bridge.upload_proxy import (UploadError, UploadProxy, UploadStore, chunk_id, clean_folder, clean_name, client_ip,
                                 parse_trusted, pinned_purl, up2k_chunksize)

try:
    import copyparty  # noqa: F401
    from copyparty.up2k import up2k_chunksize as cp_chunksize

    HAVE_COPYPARTY = True
except ImportError:  # pragma: no cover
    HAVE_COPYPARTY = False

needs_copyparty = pytest.mark.skipif(not HAVE_COPYPARTY, reason="copyparty is not installed")
MiB = 1024 * 1024


# ---------------------------------------------------------------- protocol invariants --------------------------------


@needs_copyparty
def test_chunk_size_is_exactly_copypartys_own():
    sizes = [0, 1, MiB - 1, MiB, MiB + 1, 256 * MiB, 256 * MiB + 1, 300 * MiB, 2 * 1024 * MiB, 7 * 1024 * MiB,
             128 * 1024 * MiB, 128 * 1024 * MiB + 1, 200 * 1024 * MiB, 500 * 1024 * MiB, 3 * 1024 ** 4]
    sizes += [i * 7_777_777 for i in range(1, 400)]
    for s in sizes:
        assert up2k_chunksize(s) == cp_chunksize(s), s


def test_chunk_id_is_44_char_base64url_of_sha512_prefix():
    cid = chunk_id(b"hello")
    assert len(cid) == 44 and up.CHUNK_ID_RE.match(cid)
    import base64
    import hashlib

    assert base64.urlsafe_b64decode(cid) == hashlib.sha512(b"hello").digest()[:33]


# ---------------------------------------------------------------- paths ----------------------------------------------


@pytest.mark.parametrize("bad", ["../bob", "a/../../b", "/abs", "~/x", "C:/x", ".hidden", "a/.hist/b", "a\\b", "a//b",
                                 "a/./b", "x\x00y", "x\ny", "a" * 300])
def test_folders_that_could_leave_the_volume_are_refused(bad):
    with pytest.raises(UploadError) as ex:
        clean_folder(bad)
    assert ex.value.status == 400


def test_ordinary_folders_and_names_pass_and_are_url_encoded():
    assert clean_folder("") == [] and clean_folder("Trip 2026/Day 1/") == ["Trip 2026", "Day 1"]
    assert clean_folder("Zürich 2026-01-02 X4") == ["Zürich 2026-01-02 X4"]
    assert up.url_path("/alice", ["Trip 2026", "a#b?c"]) == "/alice/Trip%202026/a%23b%3Fc/"
    assert clean_name("VID_20260101_000000_00_001.insv") == "VID_20260101_000000_00_001.insv"
    for bad in ["x.PARTIAL", "x.partial", ".x", "a/b", ""]:
        with pytest.raises(UploadError):
            clean_name(bad)


def test_copypartys_answer_must_stay_inside_the_persons_volume():
    assert pinned_purl("/alice/Trip%202026/", "/alice") == "/alice/Trip%202026/"
    for bad in ["/bob/x/", "/alice/../bob/", "", None, "/"]:
        with pytest.raises(UploadError):
            pinned_purl(bad, "/alice")


# ---------------------------------------------------------------- client address -------------------------------------


def test_forwarded_for_is_believed_only_from_the_trusted_proxy():
    trusted = parse_trusted("198.51.100.7, 203.0.113.0/24")
    assert client_ip("198.51.100.7", "192.0.2.50", trusted) == "192.0.2.50"
    assert client_ip("203.0.113.4", "1.2.3.4, 192.0.2.51", trusted) == "192.0.2.51"  # the proxy's own (last) value
    assert client_ip("192.0.2.60", "6.6.6.6", trusted) == "192.0.2.60"  # anyone else: the socket peer
    assert client_ip("198.51.100.7", "not-an-ip", trusted) == "198.51.100.7"
    assert client_ip("198.51.100.7", None, trusted) == "198.51.100.7"
    assert parse_trusted("junk 198.51.100.7") == parse_trusted("198.51.100.7")


# ---------------------------------------------------------------- guard + store --------------------------------------


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_guard_stops_logins_and_refusals_before_copypartys_ban_thresholds():
    c = Clock()
    g = up.Guard(c)
    for _ in range(up.AUTH_LIMIT):
        assert g.login_allowed("alice", "1.1.1.1") == 0
        g.login_failed("alice", "1.1.1.1")
    assert g.login_allowed("alice", "1.1.1.1") > 0
    assert g.login_allowed("bob", "1.1.1.1") > 0  # same address: copyparty would count it too
    assert g.login_allowed("bob", "2.2.2.2") == 0
    c.t += up.AUTH_WINDOW_S + 1
    assert g.login_allowed("alice", "1.1.1.1") == 0
    for _ in range(up.BAD_LIMIT):
        g.refused("alice")
    assert g.paused_for("alice") > 0 and g.paused_for("bob") == 0
    c.t += up.BAD_WINDOW_S + 1
    assert g.paused_for("alice") == 0
    assert up.AUTH_LIMIT < 9 and up.BAD_LIMIT < 9  # copyparty bans at 9


def test_store_is_private_and_never_returns_the_password(tmp_path):
    s = UploadStore(str(tmp_path / "uploads.json"))
    s.save_login("alice", "alice", "s3cret", "/alice")
    mode = stat.S_IMODE(os.stat(tmp_path / "uploads.json").st_mode)
    assert mode == 0o600
    assert "s3cret" not in json.dumps(s.public("alice"))
    assert s.public("alice")["password_set"] is True
    assert UploadStore(str(tmp_path / "uploads.json")).login_of("alice") == ("alice", "s3cret", "/alice")
    assert s.update_settings("alice", {"parallel": 2, "trigger_extensions": [".LRV", "insv"]})["trigger_extensions"] == ["insv", "lrv"]
    for bad in [{"parallel": 0}, {"parallel": True}, {"nope": 1}, {"auto_folders": "yes"}]:
        with pytest.raises(UploadError):
            s.update_settings("alice", bad)
    s.forget_login("alice")
    assert s.login_of("alice") is None


# ---------------------------------------------------------------- real copyparty -------------------------------------


KEY = "x-test-key-0123456789abcdef"


def _start_copyparty(tmp_path, a_perms="rwmd", idp=False):
    """A real copyparty like the live one: --usernames, one rwmd volume per person, bans per X-Forwarded-For.
    idp: also believes X-Bridge-User on requests that carry the KEY header."""
    if not HAVE_COPYPARTY:
        pytest.skip("copyparty is not installed")
    root = tmp_path / "srv"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    port = free_port()
    accounts = ["-a", "alice:apw", "-a", "bob:bpw"]
    if idp:
        accounts += ["--idp-h-usr", "X-Bridge-User", "--idp-h-key", KEY,
                     "--chpw", "--chpw-db", str(tmp_path / "chpw.json"), "--auth-ord", "pw,idp,ipu"]
    proc = subprocess.Popen([sys.executable, "-m", "copyparty", "-i", "127.0.0.1", "-p", str(port), "--usernames",
                             *accounts, "-v", f"{root / 'a'}:alice:{a_perms},alice",
                             "-v", f"{root / 'b'}:bob:rwmd,bob", "--xff-src", "127.0.0.0/8", "--rproxy", "1",
                             "--hist", str(tmp_path / "hist"), "-q", "--no-crt"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(url + "/", timeout=0.5)
            break
        except requests.RequestException:
            time.sleep(0.1)
    else:  # pragma: no cover
        proc.kill()
        pytest.fail("copyparty did not start")
    return proc, type("CP", (), {"url": url, "a": root / "a", "b": root / "b"})


def free_port() -> int:
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


@pytest.fixture
def cp(tmp_path):
    """A real copyparty like the live one: --usernames, one rwmd volume per person, bans per X-Forwarded-For."""
    if not HAVE_COPYPARTY:
        pytest.skip("copyparty is not installed")
    root = tmp_path / "srv"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "copyparty", "-i", "127.0.0.1", "-p", str(port), "--usernames",
                             "-a", "alice:apw", "-a", "bob:bpw", "-v", f"{root / 'a'}:alice:rwmd,alice",
                             "-v", f"{root / 'b'}:bob:rwmd,bob", "--xff-src", "127.0.0.0/8", "--rproxy", "1",
                             "--hist", str(tmp_path / "hist"), "-q", "--no-crt"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(url + "/", timeout=0.5)
            break
        except requests.RequestException:
            time.sleep(0.1)
    else:  # pragma: no cover
        proc.kill()
        pytest.fail("copyparty did not start")
    yield type("CP", (), {"url": url, "a": root / "a", "b": root / "b"})
    proc.terminate()
    proc.wait(10)


class Counting(requests.Session):
    """Records every request the bridge sends to copyparty."""

    def __init__(self):
        super().__init__()
        self.sent: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kw):
        self.sent.append((method, url, dict(kw.get("headers") or {})))
        return super().request(method, url, **kw)


@pytest.fixture
def proxy(cp, tmp_path):
    http = Counting()
    from bridge.upload_receipts import Receipts

    p = UploadProxy(cp.url, UploadStore(str(tmp_path / "uploads.json")), session=http,
                    receipts=Receipts(str(tmp_path / "receipts.db")))
    p.http_log = http
    return p


def ids_of(data: bytes) -> list[str]:
    cs = up2k_chunksize(len(data))
    return [chunk_id(data[i:i + cs]) for i in range(0, len(data), cs)]


def send_all(p: UploadProxy, uid: str, data: bytes, need: list[str], wark: str, ip: str = "127.0.0.9") -> None:
    cs = up2k_chunksize(len(data))
    ids = ids_of(data)
    for h in need:
        i = ids.index(h)
        piece = data[i * cs:(i + 1) * cs]
        assert p.chunk(uid, ip, wark, h, len(piece), io.BytesIO(piece)) == {"ok": True}


def hs(p, data, name="clip.mp4", folder="Trip", uid="alice", lmod=1_700_000_000):
    return p.handshake(uid, "127.0.0.9", {"folder": folder, "name": name, "size": len(data), "lmod": lmod, "hash": ids_of(data)})


def test_wrong_password_costs_one_request_and_is_never_retried(proxy, cp):
    with pytest.raises(UploadError) as ex:
        proxy.save_login("alice", "127.0.0.9", "alice", "wrong", "/alice")
    assert ex.value.kind == "auth"
    assert len(proxy.http_log.sent) == 1
    with pytest.raises(UploadError) as ex:
        proxy.ls("alice", "127.0.0.9", "")
    assert ex.value.kind == "needs_password" and len(proxy.http_log.sent) == 1  # nothing saved, nothing sent


def test_a_login_for_someone_elses_volume_is_refused_by_copyparty_and_not_saved(proxy):
    with pytest.raises(UploadError) as ex:
        proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/bob")
    assert ex.value.kind == "auth" and proxy.store.login_of("alice") is None


def test_new_file_is_uploaded_and_confirmed(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(int(2.5 * MiB))
    first = hs(proxy, data, folder="Trip 2026")
    assert first["chunk_size"] == MiB and len(first["need"]) == 3 and not first["complete"] and not first["unmatched"]
    send_all(proxy, "alice", data, first["need"], first["wark"])
    done = hs(proxy, data, folder="Trip 2026")
    assert done["complete"] and done["need"] == []
    assert (cp.a / "Trip 2026" / "clip.mp4").read_bytes() == data
    assert not (cp.a / "Trip 2026" / "clip.mp4.PARTIAL").exists()
    listing = proxy.ls("alice", "127.0.0.9", "Trip 2026")
    assert listing["files"] == [{"name": "clip.mp4", "size": len(data), "mtime": 1_700_000_000, "partial": False}]
    # every request carried exactly one forwarded address: the client's, never the bridge's
    assert {h["X-Forwarded-For"] for _m, _u, h in proxy.http_log.sent} == {"127.0.0.9"}


def test_a_file_already_there_needs_nothing_and_no_duplicate_name_appears(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(MiB + 5)
    a = hs(proxy, data)
    send_all(proxy, "alice", data, a["need"], a["wark"])
    assert hs(proxy, data)["complete"]
    again = hs(proxy, data)  # what the page sends when the file is picked again: nothing needed -> no confirm
    assert again["complete"] and again["need"] == []
    assert sorted(os.listdir(cp.a / "Trip")) == ["clip.mp4"]


def test_resume_sends_only_the_missing_chunks(proxy, cp, tmp_path):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(3 * MiB)
    a = hs(proxy, data)
    send_all(proxy, "alice", data, a["need"][:1], a["wark"])
    listing = proxy.ls("alice", "127.0.0.9", "Trip")
    assert listing["files"][0]["partial"] is True  # 0-byte final + .PARTIAL = in progress, not "already there"
    # the page is reloaded and the bridge restarted: a new proxy, same saved login
    p2 = UploadProxy(cp.url, UploadStore(str(tmp_path / "uploads.json")))
    b = hs(p2, data)
    assert len(b["need"]) == 2 and set(b["need"]) == set(a["need"][1:])
    send_all(p2, "alice", data, b["need"], b["wark"])
    assert hs(p2, data)["complete"] and (cp.a / "Trip" / "clip.mp4").read_bytes() == data


def test_the_same_bytes_unfinished_elsewhere_is_a_stale_partial(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(2 * MiB)
    a = hs(proxy, data, folder="One")
    send_all(proxy, "alice", data, a["need"][:1], a["wark"])
    with pytest.raises(UploadError) as ex:
        hs(proxy, data, folder="Two")
    assert ex.value.kind == "stalePartial" and ex.value.status == 409
    assert "One" in (ex.value.extra.get("partial_at") or "")


def test_chunks_are_checked_against_the_handshake_before_anything_is_sent(proxy):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(MiB + 10)
    a = hs(proxy, data)
    before = len(proxy.http_log.sent)
    cases = [("x" * 44, 10), (a["need"][0], MiB + 1), (a["need"][1], MiB)]  # unknown id, too long, wrong length
    for cid, n in cases:
        with pytest.raises(UploadError) as ex:
            proxy.chunk("alice", "127.0.0.9", a["wark"], cid, n, io.BytesIO(b"\0" * n))
        assert ex.value.extra.get("unread") is True
    with pytest.raises(UploadError) as ex:  # bob can't use alice's handshake
        proxy.chunk("bob", "127.0.0.9", a["wark"], a["need"][0], MiB, io.BytesIO(b"\0" * MiB))
    assert ex.value.kind in ("rehandshake", "needs_password")
    assert len(proxy.http_log.sent) == before


def test_a_refused_chunk_stops_the_person_until_a_new_password(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(MiB + 10)
    a = hs(proxy, data)
    # the password is changed on the server side: simulate by saving a wrong one directly
    proxy.store.save_login("alice", "alice", "changed", "/alice")
    with pytest.raises(UploadError) as ex:
        hs(proxy, data)
    assert ex.value.kind == "needs_password"
    sent = len(proxy.http_log.sent)
    with pytest.raises(UploadError):
        hs(proxy, data)
    with pytest.raises(UploadError):
        proxy.chunk("alice", "127.0.0.9", a["wark"], a["need"][0], MiB, io.BytesIO(b"\0" * MiB))
    assert len(proxy.http_log.sent) == sent  # stopped: nothing more reaches copyparty
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    assert hs(proxy, data)["need"]


def test_empty_file(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    r = hs(proxy, b"", name="empty.txt")
    assert r["complete"] and (cp.a / "Trip" / "empty.txt").read_bytes() == b""


def test_bad_handshakes_are_refused_by_the_bridge(proxy):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    before = len(proxy.http_log.sent)
    data = os.urandom(10)
    for body in [{"folder": "../bob", "name": "x", "size": 10, "lmod": 1, "hash": ids_of(data)},
                 {"folder": "", "name": "x", "size": 10, "lmod": 1.5, "hash": ids_of(data)},
                 {"folder": "", "name": "x", "size": 10, "lmod": 1, "hash": []},
                 {"folder": "", "name": "x", "size": 10, "lmod": 1, "hash": ["zz"]},
                 {"folder": "", "name": "x.PARTIAL", "size": 10, "lmod": 1, "hash": ids_of(data)}]:
        with pytest.raises(UploadError) as ex:
            proxy.handshake("alice", "127.0.0.9", body)
        assert ex.value.status == 400
    assert len(proxy.http_log.sent) == before


# ---------------------------------------------------------------- the HTTP routes, end to end -----------------------


class FakeImmich:
    """Just enough Immich for sign-in: /api/auth/login, /api/users/me, /api/auth/logout."""

    def __init__(self):
        self.accounts = {"alice@example.test": ("pw-a", "tok-a", "user-a"), "bob@example.test": ("pw-b", "tok-b", "user-b"),
                         "zed@example.test": ("pw-z", "tok-z", "user-z")}
        self.logouts: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _j(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path == "/api/auth/login":
                    acct = outer.accounts.get(body.get("email"))
                    if not acct or acct[0] != body.get("password"):
                        return self._j(401, {"message": "Incorrect email or password"})
                    return self._j(201, {"accessToken": acct[1], "userId": acct[2]})
                if self.path == "/api/auth/logout":
                    outer.logouts.append(self.headers.get("x-immich-user-token"))
                    return self._j(200, {"successful": True})
                self._j(404, {})

            def do_GET(self):
                tok = self.headers.get("x-immich-user-token")
                for email, (_pw, t, uid) in outer.accounts.items():
                    if t == tok and self.path == "/api/users/me":
                        return self._j(200, {"id": uid, "name": email.split("@")[0].title(), "email": email})
                self._j(401, {})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def site(proxy, cp):
    yield from _site(proxy, cp)


def _site(proxy, cp, house=False):
    """The bridge's upload routes behind a real HTTP server, the way server.py dispatches to them."""
    immich = FakeImmich()
    people = {"alice": {"name": "Alice", "cp_logins": ["alice"], "iid": "user-a"},
              "bob": {"name": "Bob", "cp_logins": ["bob"], "iid": "user-b"}}
    house_people = {"alice@example.test": "alice", "bob@example.test": "bob"}  # allowed house accounts only
    routes = UploadRoutes(proxy, lambda: immich.url, lambda: True, parse_trusted("127.0.0.1" if house else "127.0.0.2"),
                          lambda uid: people.get(uid), house_signin=lambda: house, house_person=house_people.get,
                          problems=UploadProblems(":memory:"))
    from bridge.server import TokenCheck

    tokens = TokenCheck(lambda: immich.url)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send_bytes(self, code, body, ctype, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code, obj):
            self._send_bytes(code, json.dumps(obj).encode(), "application/json")

        def _clen(self):
            return int(self.headers.get("Content-Length") or 0)

        def _read_json_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self._send_json(400, {"error": "bad json"})
                return None

        def _require_api(self):
            if self.headers.get("X-Bridge-Token") == "admin-token":
                return True
            self._send_json(401, {"error": "missing or wrong token"})
            return False

        def _immich_caller(self, token=None):
            token = token if token is not None else self.headers.get("X-Immich-Token", "")
            verdict, who = tokens.check(token)
            if verdict != "ok":
                self._send_json(401, {"error": "token not accepted"})
                return None
            uid = next((k for k, v in people.items() if v["iid"] == who["id"]), None)
            if uid is None:
                self._send_json(404, {"error": "not a bridge user"})
                return None
            return uid, who

        def _go(self, method):
            from bridge.upload_api import query_of

            if not routes.handle(self, method, *query_of(self.path)):
                self._send_json(404, {"error": "not ours"})

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_PUT(self):
            self._go("PUT")

        def do_DELETE(self):
            self._go("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield type("Site", (), {"base": base, "immich": immich, "proxy": proxy, "cp": cp, "routes": routes})
    srv.shutdown()
    immich.close()


def call(site, method, path, body=None, token=None, headers=None, data=None):
    h = dict(headers or {})
    if token:
        h["X-Immich-Token"] = token
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    r = requests.request(method, site.base + path, data=data, headers=h, timeout=30)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def test_sign_in_then_upload_through_the_routes(site):
    st, body = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    assert st == 200 and body["user"] == "alice" and body["token"] == "tok-a"
    tok = body["token"]
    st, me = call(site, "GET", "/api/upload/me", token=tok)
    assert st == 200 and me["needs_password"] and me["cp_user"] == "alice" and me["volume"] == "/alice"
    st, me = call(site, "POST", "/api/upload/login", {"password": "apw"}, token=tok)
    assert st == 200 and me["password_set"] and not me["needs_password"]
    assert "apw" not in json.dumps(me)
    data = os.urandom(2 * MiB + 3)
    st, h = call(site, "POST", "/api/upload/handshake", {"folder": "Trip", "name": "v.mp4", "size": len(data),
                                                          "lmod": 1_700_000_000, "hash": ids_of(data)}, token=tok)
    assert st == 200 and len(h["need"]) == 3
    cs = h["chunk_size"]
    ids = ids_of(data)
    for cid in h["need"]:
        i = ids.index(cid)
        st, r = call(site, "POST", "/api/upload/chunk", token=tok, data=data[i * cs:(i + 1) * cs],
                     headers={"X-Up2k-Wark": h["wark"], "X-Up2k-Hash": cid, "Content-Type": "application/octet-stream"})
        assert st == 200, r
    st, h2 = call(site, "POST", "/api/upload/handshake", {"folder": "Trip", "name": "v.mp4", "size": len(data),
                                                           "lmod": 1_700_000_000, "hash": ids}, token=tok)
    assert st == 200 and h2["complete"]
    assert (site.cp.a / "Trip" / "v.mp4").read_bytes() == data
    st, ls = call(site, "GET", "/api/upload/ls?folder=Trip", token=tok)
    assert st == 200 and ls["files"][0]["name"] == "v.mp4"


def test_a_signed_in_person_only_ever_uploads_as_themselves(site):
    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    st, _ = call(site, "POST", "/api/upload/login", {"password": "apw", "user": "bob"}, token=a["token"])
    assert st == 200 and site.proxy.store.login_of("bob") is None  # `user` is ignored for a signed-in person
    data = os.urandom(10)
    st, body = call(site, "POST", "/api/upload/handshake", {"folder": "../bob", "name": "x", "size": 10, "lmod": 1,
                                                             "hash": ids_of(data)}, token=a["token"])
    assert st == 400 and body["kind"] == "invalid"
    assert not os.listdir(site.cp.b)


def test_wrong_immich_password_and_non_bridge_accounts(site):
    st, body = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "nope"})
    assert st == 401 and body["kind"] == "auth" and "OAuth" in body["error"]
    st, body = call(site, "POST", "/api/session", {"email": "zed@example.test", "password": "pw-z"})
    assert st == 404
    for _ in range(50):  # the logout runs right after the answer is sent
        if site.immich.logouts:
            break
        time.sleep(0.05)
    assert site.immich.logouts == ["tok-z"]  # no session left behind for a non-person
    for _ in range(4):
        call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "nope"})
    st, body = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    assert st == 429 and body["kind"] == "guard"


def test_passwords_are_only_taken_over_https_or_locally(site):
    # a request that arrives through the trusted front door must say it was https
    st, body = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"},
                    headers={"X-Forwarded-For": "192.0.2.50"})
    assert st == 200  # this test client is 127.0.0.1 (local), not the trusted proxy 127.0.0.2
    routes_ip = UploadRoutes(None, lambda: "", lambda: True, parse_trusted("127.0.0.1"), lambda u: None)

    class H:
        client_address = ("127.0.0.1", 1)
        headers = {"X-Forwarded-For": "192.0.2.50", "X-Forwarded-Proto": "http"}

    assert routes_ip.ip_of(H) == "192.0.2.50"
    H.headers = {"X-Forwarded-For": "192.0.2.50", "X-Forwarded-Proto": "https"}
    assert routes_ip._secure(H)


def test_admin_uploads_for_the_chosen_person_with_the_bridge_token(site):
    adm = {"X-Bridge-Token": "admin-token"}
    st, body = call(site, "GET", "/api/upload/me", headers=adm)
    assert st == 400  # must name the person
    st, me = call(site, "POST", "/api/upload/login", {"password": "bpw", "user": "bob"}, headers=adm)
    assert st == 200 and me["user"] == "bob" and me["volume"] == "/bob"
    st, _ = call(site, "GET", "/api/upload/me?user=alice", headers={"X-Bridge-Token": "wrong"})
    assert st == 401


def test_chunk_without_content_length_or_handshake(site):
    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    call(site, "POST", "/api/upload/login", {"password": "apw"}, token=a["token"])
    st, body = call(site, "POST", "/api/upload/chunk", token=a["token"], data=b"\0" * 100,
                    headers={"X-Up2k-Wark": "W" * 40, "X-Up2k-Hash": "h" * 44})
    assert st == 409 and body["kind"] == "rehandshake"


# ---------------------------------------------------------------- wired into the real server.py ---------------------


def test_the_real_server_dispatches_upload_routes_and_keeps_its_own(tmp_path, cp):
    from bridge.config import Config
    from bridge.server import serve
    from bridge.state import StateStore
    from bridge.users import MAIN_ID
    from bridge.worker import ImportWorker

    immich = FakeImmich()
    cfg = Config(immich_url=immich.url, api_key="k", watch_dirs=[str(tmp_path)], state_db=str(tmp_path / "state.db"),
                 token="admin-token", bind_host="127.0.0.1", bind_port=0)
    state = StateStore(cfg.state_db)
    worker = ImportWorker(cfg, state, object(), {"jpg"})
    worker.immich_user = {"id": "user-a", "name": "Alice"}  # a single-person bridge: main = Alice's account
    proxy = UploadProxy(cp.url, UploadStore(str(tmp_path / "uploads.json")))
    routes = UploadRoutes(proxy, lambda: cfg.immich_url, lambda: True, [], lambda uid: {"name": "Alice", "cp_logins": ["alice"]})
    servers = []
    try:
        for uploads in (routes, None):
            httpd = serve(cfg, state, worker, uploads=uploads)
            servers.append(httpd)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{httpd.server_port}"
            r = requests.post(base + "/api/session", json={"email": "alice@example.test", "password": "pw-a"}, timeout=10)
            if uploads is None:
                assert r.status_code == 404  # feature off: the route does not exist
                assert requests.get(base + "/healthz", timeout=10).status_code == 200
                continue
            assert r.status_code == 200 and r.json()["user"] == MAIN_ID
            tok = r.json()["token"]
            me = requests.get(base + "/api/upload/me", headers={"X-Immich-Token": tok}, timeout=10).json()
            assert me["user"] == MAIN_ID and me["volume"] == "/alice"
            r = requests.post(base + "/api/upload/login", json={"password": "apw"}, headers={"X-Immich-Token": tok}, timeout=10)
            assert r.status_code == 200 and r.json()["password_set"]
            data = os.urandom(MiB + 1)
            r = requests.post(base + "/api/upload/handshake", headers={"X-Immich-Token": tok}, timeout=10,
                              json={"folder": "T", "name": "a.jpg", "size": len(data), "lmod": 1, "hash": ids_of(data)})
            h = r.json()
            ids = ids_of(data)
            for cid in h["need"]:
                i = ids.index(cid)
                piece = data[i * MiB:(i + 1) * MiB]
                rr = requests.post(base + "/api/upload/chunk", data=piece, timeout=30, headers={
                    "X-Immich-Token": tok, "X-Up2k-Wark": h["wark"], "X-Up2k-Hash": cid})
                assert rr.status_code == 200, rr.text
            assert (cp.a / "T" / "a.jpg").read_bytes() == data
            assert requests.get(base + "/healthz", timeout=10).status_code == 200  # the bridge's own routes still answer
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
        immich.close()


# ---------------------------------------------------------------- receipts and plan routes ---------------------------


def test_the_bridge_writes_the_receipt_when_copyparty_confirms_and_the_page_can_only_add_facts(proxy, cp):
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(MiB + 7)
    body = {"folder": "Trip", "name": "clip.mp4", "size": len(data), "lmod": 1, "hash": ids_of(data),
            "local_path": "laptop: Card/DCIM/clip.mp4", "device": "laptop", "mtime_ms": 1000}
    first = proxy.handshake("alice", "127.0.0.9", body)
    assert "receipt" not in first  # not on copyparty yet: no receipt
    send_all(proxy, "alice", data, first["need"], first["wark"])
    done = proxy.handshake("alice", "127.0.0.9", body)
    rid = done["receipt"]
    rec = proxy.receipts.get("alice", rid)
    assert rec["copyparty_url"] == "/alice/Trip/clip.mp4" and rec["chunk_hashes"] == ids_of(data)
    assert rec["upload_confirmed"] == 1 and rec["source_checked"] == 0 and rec["local_path"].endswith("clip.mp4")
    assert proxy.handshake("alice", "127.0.0.9", body)["receipt"] == rid  # same file again: same receipt
    r = proxy.receipts
    with pytest.raises(ValueError):  # deleting before a matching re-read is refused
        r.mark("alice", rid, source_deleted=True)
    with pytest.raises(ValueError):  # a re-read that differs is refused
        r.mark("alice", rid, chunk_ids=ids_of(data)[:1] + ["x" * 44], source_checked=True)
    assert r.mark("alice", rid, chunk_ids=ids_of(data), source_checked=True)["source_checked"] == 1
    assert r.mark("alice", rid, source_deleted=True)["source_deleted"] == 1
    assert r.list("alice", pending_only=True) == [] and r.list("bob") == []
    with pytest.raises(LookupError):
        r.mark("bob", rid, source_deleted=True)


def test_plan_and_receipts_over_http(site):
    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    tok = a["token"]
    st, ans = call(site, "POST", "/api/upload/plan", {"files": [
        {"id": "1", "path": "Card/VID_20260502_143012_00_057.insv", "size": 5000, "mtime": 0, "mday": "2026-05-02"},
        {"id": "2", "path": "Card/LRV_20260502_143012_01_057.lrv", "size": 300, "mtime": 0}], "today": "2026-05-03"}, token=tok)
    assert st == 200 and ans["need"][0]["id"] == "1"  # the bridge asks for the trailer, not the whole file
    import base64 as b64

    data = bytes(5000)
    plan = ans
    for _ in range(10):  # trailer, then (no camera model yet) the QuickTime check, as the app does
        if "need" not in plan:
            break
        st, plan = call(site, "POST", "/api/upload/plan", {"plan_id": plan["plan_id"], "ranges": [
            {"id": n["id"], "pos": n["pos"], "data": b64.b64encode(data[n["pos"]:n["pos"] + n["len"]]).decode()}
            for n in plan["need"]]}, token=tok)
    assert st == 200 and plan["groups"][0]["folder"] == "2026-05-02 Camera" and len(plan["groups"][0]["files"]) == 2
    st, body = call(site, "GET", "/api/upload/receipts?pending=1", token=tok)
    assert st == 200 and body == {"receipts": []}
    st, body = call(site, "POST", "/api/upload/receipts", {"id": 999, "source_deleted": True}, token=tok)
    assert st == 404


def test_mqtt_counts_and_events(proxy, cp):
    said = []
    proxy.event = lambda level, msg: said.append((level, msg))
    proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(MiB + 3)
    a = hs(proxy, data)
    send_all(proxy, "alice", data, a["need"], a["wark"])
    hs(proxy, data)
    hs(proxy, data)  # picked again: already there, no second "uploaded"
    assert [m for m in said if "uploaded" in m[1]] == [("info", "alice uploaded clip.mp4 (1 MiB) from the browser")]
    s = proxy.summary()
    assert s["people_uploading"] == 1 and s["chunks"] == 2 and s["bytes"] == len(data) and s["bytes_per_s"] > 0
    assert set(s) == {"people_uploading", "bytes_per_s", "files_confirmed", "chunks", "bytes", "failures", "needs_password",
                      "identity_login", "identity_refused"}
    proxy.store.save_login("alice", "alice", "changed", "/alice")
    with pytest.raises(UploadError):
        hs(proxy, data)
    assert said[-1][0] == "warn" and proxy.summary()["needs_password"] == 1


def test_llms_txt_mentions_uploads_only_when_they_are_on():
    from bridge.config import Config
    from bridge.server import llms_txt

    cfg = Config(immich_url="http://immich", api_key="k", watch_dirs=[], copyparty_url="http://copyparty:3923")
    assert "ImmichBridge/state/uploads" in llms_txt(cfg) and "/api/upload/handshake" in llms_txt(cfg)
    cfg.copyparty_url = ""
    assert "/api/upload" not in llms_txt(cfg) and "state/uploads" not in llms_txt(cfg)


def test_a_403_says_the_device_may_be_blocked(proxy):
    # a real 403: a valid login on someone else's volume (a banned address also gets 403 on everything)
    with pytest.raises(UploadError) as ex:
        proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/bob")
    assert "did not accept" in ex.value.message and "24 hours" in ex.value.message
    # a refused chunk/handshake with 403 says the same; a 401 just asks for the password
    from bridge.upload_proxy import UploadProxy as UP

    class R:
        def __init__(self, code):
            self.status_code, self.text = code, ""

    assert "24 hours" in proxy._refusal("alice", R(403), "handshake").message
    assert "24 hours" not in proxy._refusal("alice", R(401), "handshake").message
    assert UP


def test_a_capture_partly_uploaded_before_is_planned_into_the_same_folder(site):
    import base64 as b64

    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    tok = a["token"]
    call(site, "POST", "/api/upload/login", {"password": "apw"}, token=tok)
    osv = os.urandom(5000)
    st, h = call(site, "POST", "/api/upload/handshake", {"folder": "Engagement shoot", "name": "CAM_20261124010000_0001_D.OSV",
                                                         "size": len(osv), "lmod": 1, "hash": ids_of(osv)}, token=tok)
    send_all(site.proxy, "alice", osv, h["need"], h["wark"])
    st, h = call(site, "POST", "/api/upload/handshake", {"folder": "Engagement shoot", "name": "CAM_20261124010000_0001_D.OSV",
                                                         "size": len(osv), "lmod": 1, "hash": ids_of(osv)}, token=tok)
    assert h["complete"] and h["receipt"]
    # later the .LRF preview of the same capture is picked together with its .OSV
    files = [{"id": "1", "path": "card/CAM_20261124010000_0001_D.OSV", "size": len(osv), "mtime": 0, "mday": "2026-11-24"},
             {"id": "2", "path": "card/CAM_20261124010000_0001_D.LRF", "size": 300, "mtime": 0, "mday": "2026-11-24"}]
    body = {"files": files, "today": "2026-12-01"}
    for _ in range(10):
        st, ans = call(site, "POST", "/api/upload/plan", body, token=tok)
        assert st == 200, ans
        if "need" not in ans:
            break
        data = {"1": osv, "2": bytes(300)}
        body = {"plan_id": ans["plan_id"], "ranges": [{"id": n["id"], "pos": n["pos"], "data": b64.b64encode(
            data[n["id"]][n["pos"]:n["pos"] + n["len"]]).decode()} for n in ans["need"]]}
    assert [g["folder"] for g in ans["groups"]] == ["Engagement shoot"] and ans["groups"][0]["earlier"] is True


# ------------------------------------------- naming the person to copyparty (kiai C-70) ---------------------------


def test_a_persons_volume_comes_from_their_folder_named_with_their_immich_id():
    iid = "00000000-1111-4222-8333-444444444444"
    assert up.person_volume(["/w/Trips", f"/w/alex-{iid}/"], iid) == "/alex"
    assert up.person_volume([f"/w/alex-{iid}"], "someone-else") is None  # a folder of another account
    assert up.person_volume([f"/w/alex-{iid}"], "") is None  # no verified Immich id: no volume
    assert up.person_volume([f"/w/-{iid}", f"/w/.x-{iid}", f"/w/a b-{iid}"], iid) is None
    assert up.person_volume(["/w/family-oldphotos-abcd"], "abcd") == "/family-oldphotos"


def test_the_identity_key_file_is_reread_when_it_changes_and_a_refusal_clears_then(tmp_path):
    f = tmp_path / "secret"
    one, two = "x-key-one-0123456789", "x-key-two-0123456789"
    f.write_text(one + "\n")
    s = up.CopypartyIdentity(str(f))
    assert s.key() == one
    s.refuse("HTTP 401 at handshake")
    assert s.key() == one and s.refused  # same file: still refused
    time.sleep(0.01)
    new = tmp_path / "secret.new"
    new.write_text(two + "\n")
    os.replace(new, f)  # replaced by rename, as a rotation would
    assert s.key() == two and not s.refused
    for bad in ["short", "X-Bridge-User: a", "two lines-of-text-here\nx", ""]:
        f.write_text(bad)
        assert up.CopypartyIdentity(str(f)).key() is None
    f.unlink()
    assert s.key() is None


@pytest.fixture
def cps(tmp_path):
    """copyparty that believes the bridge about who a request is for."""
    proc, cp = _start_copyparty(tmp_path, idp=True)
    yield cp
    proc.terminate()
    proc.wait(10)


@pytest.fixture
def svc(cps, tmp_path):
    from bridge.upload_receipts import Receipts

    secret = tmp_path / "secrets" / "identity-key"
    secret.parent.mkdir()
    secret.write_text(KEY + "\n")
    secret.chmod(0o600)
    http = Counting()
    vols = {"alice": "/alice", "bob": "/bob"}
    p = UploadProxy(cps.url, UploadStore(str(tmp_path / "uploads.json")), session=http,
                    receipts=Receipts(str(tmp_path / "receipts.db")), identity=up.CopypartyIdentity(str(secret)),
                    volume_of=lambda uid: vols.get(uid))
    p.http_log, p.secret, p.vols = http, secret, vols
    return p


@pytest.fixture
def svc_site(svc, cps):
    yield from _site(svc, cps)


def test_with_the_identity_key_nobody_saves_a_password_and_files_land_in_their_own_volume(svc, cps, tmp_path):
    assert svc.identity_active() and svc.summary()["identity_login"] and svc.summary()["needs_password"] == 0
    with pytest.raises(UploadError) as ex:
        svc.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    assert ex.value.kind == "not_needed" and not svc.http_log.sent
    data = os.urandom(MiB + 5)
    h = hs(svc, data)
    send_all(svc, "alice", data, h["need"], h["wark"])
    assert hs(svc, data)["complete"]
    assert (cps.a / "Trip" / "clip.mp4").read_bytes() == data and not os.listdir(cps.b)
    assert all("Authorization" not in hd and hd["X-Bridge-User"] == "alice" and hd[KEY] == "1" for _, _, hd in svc.http_log.sent)
    assert all(hd.get("X-Forwarded-For") == "127.0.0.9" for _, _, hd in svc.http_log.sent)
    stored = (tmp_path / "uploads.json").read_text() if (tmp_path / "uploads.json").exists() else ""
    assert KEY not in stored


def test_a_signed_in_person_cannot_read_or_write_another_persons_volume(svc_site):
    """kiai C-70: neither the page nor its headers can choose the person."""
    site = svc_site
    (site.cp.b / "bobs-private.jpg").write_bytes(b"bob's")
    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    tok = a["token"]
    st, me = call(site, "GET", "/api/upload/me", token=tok)
    assert st == 200 and me["identity_login"] and not me["needs_password"] and me["volume"] == "/alice"
    st, body = call(site, "POST", "/api/upload/login", {"password": "x", "volume": "/bob"}, token=tok)
    assert st == 409 and body["kind"] == "not_needed"
    # read: nothing of bob's is visible, whatever the page asks for
    for q in ["", "../bob", "%2e%2e/bob", "/bob"]:
        st, ls = call(site, "GET", "/api/upload/ls?folder=" + q + "&user=bob&volume=/bob", token=tok)
        assert st in (200, 400)
        assert "bobs-private.jpg" not in json.dumps(ls)
    # write: page-sent person/volume/folder never reach bob's volume
    data = os.urandom(3000)
    for extra in [{"user": "bob"}, {"volume": "/bob"}, {"folder": "../bob"}, {"folder": "/bob"}]:
        body = {"folder": "Trip", "name": "x.jpg", "size": len(data), "lmod": 1, "hash": ids_of(data), **extra}
        st, h = call(site, "POST", "/api/upload/handshake", body, token=tok)
        if st == 200:
            for cid in h["need"]:
                st2, r = call(site, "POST", "/api/upload/chunk", token=tok, data=data,
                              headers={"X-Up2k-Wark": h["wark"], "X-Up2k-Hash": cid, "Content-Type": "application/octet-stream"})
                assert st2 == 200, r
    assert sorted(os.listdir(site.cp.b)) == ["bobs-private.jpg"]
    assert (site.cp.a / "Trip" / "x.jpg").read_bytes() == data
    # a person the bridge has no volume for gets nothing at all
    site.proxy.vols.pop("bob")
    _, b = call(site, "POST", "/api/session", {"email": "bob@example.test", "password": "pw-b"})
    st, me = call(site, "GET", "/api/upload/me", token=b["token"])
    assert st == 200 and me["no_volume"]
    n = len(site.proxy.http_log.sent)
    st, body = call(site, "POST", "/api/upload/handshake", {"folder": "", "name": "y.jpg", "size": 3, "lmod": 1,
                                                             "hash": ids_of(b"abc")}, token=b["token"])
    assert st == 403 and body["kind"] == "no_volume" and len(site.proxy.http_log.sent) == n


def test_a_refused_key_pauses_everyone_without_more_requests_until_the_file_changes(svc, cps):
    svc.secret.write_text("x-some-other-key-0123456789\n")
    data = os.urandom(5000)
    with pytest.raises(UploadError) as ex:
        hs(svc, data)
    assert ex.value.kind == "guard" and ex.value.extra["retry_after"] > 0 and svc.summary()["identity_refused"]
    n = len(svc.http_log.sent)
    for uid in ("alice", "bob"):
        with pytest.raises(UploadError) as ex:
            hs(svc, data, uid=uid)
        assert ex.value.kind == "guard"
    assert len(svc.http_log.sent) == n  # nothing more reaches copyparty (it bans after 9)
    time.sleep(0.01)
    tmp = svc.secret.with_name("new")
    tmp.write_text(KEY + "\n")
    os.replace(tmp, svc.secret)
    h = hs(svc, data)
    send_all(svc, "alice", data, h["need"], h["wark"])
    assert hs(svc, data)["complete"] and not svc.summary()["identity_refused"]


def test_an_upload_started_with_a_persons_own_login_finishes_when_named(cps, tmp_path):
    from bridge.upload_receipts import Receipts

    p = UploadProxy(cps.url, UploadStore(str(tmp_path / "uploads.json")), receipts=Receipts(str(tmp_path / "r.db")))
    p.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    data = os.urandom(3 * MiB + 7)
    h = hs(p, data)
    assert len(h["need"]) == 4
    send_all(p, "alice", data, h["need"][:1], h["wark"])
    assert (cps.a / "Trip" / "clip.mp4.PARTIAL").exists()
    secret = tmp_path / "s"
    secret.write_text(KEY)
    p.identity, p.volume_of = up.CopypartyIdentity(str(secret)), (lambda uid: "/alice")
    h2 = hs(p, data)
    assert h2["wark"] == h["wark"] and len(h2["need"]) == 3
    send_all(p, "alice", data, h2["need"], h2["wark"])
    assert hs(p, data)["complete"] and (cps.a / "Trip" / "clip.mp4").read_bytes() == data


def test_a_403_where_the_person_may_not_write_stops_only_that_person(tmp_path):
    proc, cp = _start_copyparty(tmp_path, a_perms="r", idp=True)
    try:
        secret = tmp_path / "s"
        secret.write_text(KEY)
        p = UploadProxy(cp.url, UploadStore(str(tmp_path / "u.json")), identity=up.CopypartyIdentity(str(secret)),
                        volume_of=lambda uid: "/" + uid)
        with pytest.raises(UploadError) as ex:
            hs(p, os.urandom(100))
        assert ex.value.kind == "forbidden" and not p.summary()["identity_refused"]
    finally:
        proc.terminate()
        proc.wait(10)


# ------------------------------------------- the sign-in proxy says who the person is ---------------------------------


@pytest.fixture
def house_site(svc, cps):
    yield from _site(svc, cps, house=True)


def as_house(email, **more):
    return {"Remote-Email": email, "X-Upload-Page": "1", **more}


def test_house_sign_in_uploads_as_that_person_with_no_password_at_all(house_site):
    site = house_site
    assert call(site, "GET", "/api/upload/mode") == (200, {"signin": "house"})
    st, me = call(site, "GET", "/api/upload/me", headers=as_house("alice@example.test"))
    assert st == 200 and me["user"] == "alice" and me["volume"] == "/alice" and not me["needs_password"]
    data = os.urandom(4000)
    body = {"folder": "Trip", "name": "h.jpg", "size": len(data), "lmod": 1, "hash": ids_of(data), "user": "bob", "volume": "/bob"}
    st, h = call(site, "POST", "/api/upload/handshake?user=bob", body, headers=as_house("alice@example.test"))
    assert st == 200
    st, _ = call(site, "POST", "/api/upload/chunk", data=data, headers=as_house(
        "alice@example.test", **{"X-Up2k-Wark": h["wark"], "X-Up2k-Hash": h["need"][0], "Content-Type": "application/octet-stream"}))
    assert st == 200
    assert (site.cp.a / "Trip" / "h.jpg").read_bytes() == data and not os.listdir(site.cp.b)
    # bob does not see alice's file or her receipt
    _, ls = call(site, "GET", "/api/upload/ls?folder=Trip", headers=as_house("bob@example.test"))
    assert ls["exists"] is False
    st, body = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    assert st == 409 and body["kind"] == "not_needed"


def test_house_identity_is_refused_unless_it_is_surely_the_proxys_and_the_pages(house_site):
    site = house_site
    n = len(site.proxy.http_log.sent)
    refused = [
        ({"X-Upload-Page": "1"}, 401, "house"),  # not signed in
        ({"Remote-Email": "alice@example.test"}, 403, "house"),  # another site's page made the browser ask
        (as_house("stranger@example.test"), 403, "not_person"),  # signed in, but nobody here (or switched off)
        (as_house(""), 401, "house"),
        (as_house("alice@example.test, bob@example.test"), 403, "not_person"),
    ]
    for headers, want, kind in refused:
        st, body = call(site, "GET", "/api/upload/ls?folder=", headers=headers)
        assert (st, body["kind"]) == (want, kind), headers
    # an identity header never adds to a made-up token
    for token in ({"X-Bridge-Token": "made-up"}, {"X-Immich-Token": "made-up"}):
        assert call(site, "GET", "/api/upload/me", headers=as_house("alice@example.test", **token))[0] == 401
    site.routes.trusted = parse_trusted("198.51.100.7")  # the caller is not the proxy: a direct request to the plain port
    st, body = call(site, "GET", "/api/upload/me", headers=as_house("alice@example.test"))
    assert st == 401 and body["kind"] == "house"
    site.routes.trusted = []  # no known proxy: the header is never believed
    assert call(site, "GET", "/api/upload/mode")[1] == {"signin": "immich"}
    assert call(site, "GET", "/api/upload/me", headers=as_house("alice@example.test"))[0] == 401
    assert len(site.proxy.http_log.sent) == n


def test_without_house_sign_in_the_header_means_nothing(site):
    assert call(site, "GET", "/api/upload/mode") == (200, {"signin": "immich"})
    site.routes.trusted = parse_trusted("127.0.0.1")
    assert call(site, "GET", "/api/upload/me", headers=as_house("alice@example.test"))[0] == 401


def test_a_missing_key_file_pauses_and_never_falls_back_to_a_saved_password(svc):
    svc.store.save_login("alice", "alice", "apw", "/alice")
    svc.secret.unlink()
    with pytest.raises(UploadError) as ex:
        hs(svc, b"abc")
    assert ex.value.kind == "guard" and not svc.http_log.sent


# ------------------------------------------- what went wrong, for the nightly review ----------------------------------


def test_problems_are_counted_by_kind_survive_a_restart_and_are_forgotten_in_time(tmp_path):
    from bridge.upload_problems import KEEP_S

    now = [1_800_000_000.0]
    path = str(tmp_path / "p.db")
    p = UploadProblems(path, clock=lambda: now[0])
    for k in ["busy", "guard", "busy", "alice@example.test", "/w/a b", ""]:  # only plain code words are kept
        p.note(k)
    day = (now[0] - 86400, now[0] + 1)
    assert p.counts(*day) == [("upload:busy", 2), ("upload:guard", 1)]
    p = UploadProblems(path, clock=lambda: now[0])
    assert p.counts(*day) == [("upload:busy", 2), ("upload:guard", 1)] and p.counts(0, day[0]) == []
    now[0] += KEEP_S + 7200
    p.note("busy")
    assert p.counts(0, now[0] + 1) == [("upload:busy", 1)]
    broken = UploadProblems(str(tmp_path / "no" / "such" / "p.db"))
    broken.note("busy")  # never gets in the way
    assert broken.counts(0, now[0]) == []


def test_refusals_over_http_are_counted_without_names(site):
    call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "nope"})
    _, a = call(site, "POST", "/api/session", {"email": "alice@example.test", "password": "pw-a"})
    call(site, "POST", "/api/upload/login", {"password": "wrong"}, token=a["token"])
    call(site, "GET", "/api/upload/ls?folder=", token=a["token"])
    got = dict(site.routes.problems.counts(0, time.time() + 1))
    assert got == {"upload:signin_auth": 1, "upload:auth": 1, "upload:needs_password": 1}
