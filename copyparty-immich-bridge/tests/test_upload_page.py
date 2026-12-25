"""The upload page in a real headless Chromium against a real copyparty 1.20.26 (skipped without Playwright's
Chromium or copyparty). Synthetic files only."""

from __future__ import annotations

import os
import re
import time

import pytest

from bridge.upload_proxy import chunk_id, up2k_chunksize
from tests.test_upload_plan import insta360_trailer, jpeg_with_exif
from tests.test_upload_proxy import HAVE_COPYPARTY, MiB, cp, cps, house_site, ids_of, proxy, send_all, site, svc  # noqa: F401 (fixtures)

try:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as _p:
        _b = _p.chromium.launch()
        _b.close()
    HAVE_CHROMIUM = True
except Exception:  # pragma: no cover - no browser in this environment
    HAVE_CHROMIUM = False

pytestmark = pytest.mark.skipif(not (HAVE_CHROMIUM and HAVE_COPYPARTY), reason="needs Playwright Chromium and copyparty")


@pytest.fixture
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context(viewport={"width": 1000, "height": 900})
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    yield pg
    ctx.close()


def sign_in(page, site, cp_password="apw"):
    page.goto(site.base + "/upload")
    page.fill("#email", "alice@example.test")
    page.fill("#password", "pw-a")
    page.click("#signinForm button[type=submit]")
    page.wait_for_selector("#cplogin:not(.hidden), #app:not(.hidden)")
    if page.is_visible("#cplogin"):
        page.fill("#cpPw", cp_password)
        page.click("#cpForm button[type=submit]")


# A real MP4 header: since app build 329 (ported to the bridge) files whose first bytes are not their type are left
# out as "not a media file", so test videos must start like one.
MP4_HEAD = bytes([0, 0, 0, 20, 0x66, 0x74, 0x79, 0x70, 0x69, 0x73, 0x6F, 0x6D, 0, 0, 2, 0, 0x69, 0x73, 0x6F, 0x6D])
JS_MP4_HEAD = "[" + ",".join(str(b) for b in MP4_HEAD) + "]"


def video_bytes(n: int) -> bytes:
    return MP4_HEAD + os.urandom(n - len(MP4_HEAD))


def camera_files(tmp_path):
    d = tmp_path / "card" / "DCIM"
    d.mkdir(parents=True)
    vid = d / "VID_20260502_143012_00_057.insv"
    vid.write_bytes(video_bytes(3 * MiB) + insta360_trailer("Insta360 X4", "TESTSERIAL0001"))
    lrv = d / "LRV_20260502_143012_01_057.lrv"
    lrv.write_bytes(video_bytes(200_000))
    img = d / "IMG_20260502_150000_00_001.jpg"
    img.write_bytes(jpeg_with_exif() + os.urandom(50_000))
    return [vid, lrv, img]


def wait_done(page, n, timeout=60):
    try:
        page.wait_for_function(f"document.getElementById('runSum').textContent.indexOf('{n} done') === 0",
                               timeout=timeout * 1000)
    except Exception:  # say what the page shows, not just "timeout"
        state = page.evaluate("""() => ({sum: document.getElementById('runSum').textContent,
            banner: document.getElementById('runBanner').textContent,
            files: document.getElementById('files').innerText.slice(0, 1500)})""")
        raise AssertionError(f"not {n} done: {state} errors={getattr(page, 'errors', None)}")


def test_the_worker_hashes_exactly_like_copyparty(page, site):
    page.goto(site.base + "/upload")
    sizes = [0, 1, MiB, MiB + 1, 300 * MiB, 7 * 1024 * MiB, 200 * 1024 * MiB]
    got = page.evaluate("""(sizes) => new Promise(res => {
        const w = new Worker('/upload/worker.js');
        const enc = new TextEncoder();
        w.onmessage = e => res(e.data);
        w.postMessage({t: 'selftest', sizes, blobs: [new Blob([enc.encode('hello')]), new Blob([new Uint8Array(70000).fill(7)])]});
    })""", sizes)
    assert got["sizes"] == [up2k_chunksize(s) for s in sizes]
    assert got["ids"] == [chunk_id(b"hello"), chunk_id(bytes([7]) * 70000)]


def test_sign_in_pick_plan_upload_and_follow_into_immich(page, site, tmp_path):
    files = camera_files(tmp_path)
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f) for f in files])
    page.wait_for_selector("#groups select")
    assert page.input_value("#groups select") == "2026-05-02 X4"  # the app's name: day from the file, camera from the trailer
    page.click("#go")
    wait_done(page, 3)
    out = site.cp.a / "2026-05-02 X4"
    assert sorted(os.listdir(out)) == sorted(f.name for f in files)
    for f in files:
        assert (out / f.name).read_bytes() == f.read_bytes()
    # the bridge reports them imported: each line reaches "in Immich" and the safe-to-delete list appears
    site.routes.status_of = lambda uid, rel, size: {"stage": "imported", "detail": "", "immich_type": True}
    page.wait_for_selector("#safeCard:not(.hidden)", timeout=30000)
    assert "in Immich" in page.inner_text("#files")
    assert all(f.name in page.input_value("#safeList") for f in files)
    assert not page.errors


def test_files_already_on_the_server_start_unticked_and_need_no_upload(page, site, tmp_path):
    files = camera_files(tmp_path)
    sign_in(page, site)
    page.set_input_files("#fileIn", [str(f) for f in files])
    page.wait_for_selector("#groups select")
    page.click("#go")
    wait_done(page, 3)
    page.reload()
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f) for f in files])
    page.wait_for_function("document.getElementById('planNote').textContent.indexOf('already on the server') >= 0")
    assert page.is_checked("#groups input[type=checkbox]") is False
    assert sorted(os.listdir(site.cp.a / "2026-05-02 X4")) == sorted(f.name for f in files)  # no duplicate names


def test_resume_sends_only_the_missing_chunks(page, site, tmp_path):
    data = video_bytes(6 * MiB)
    f = tmp_path / "GX010001.MP4"
    f.write_bytes(data)
    os.utime(f, (1_700_000_000, 1_700_000_000))
    # an earlier upload of the same file stopped after 2 of 6 chunks (folder = what the page will choose)
    site.proxy.save_login("alice", "127.0.0.9", "alice", "apw", "/alice")
    folder = time.strftime("%Y-%m-%d", time.localtime(1_700_000_000)) + " Camera"
    hs = site.proxy.handshake("alice", "127.0.0.9", {"folder": folder, "name": f.name, "size": len(data), "lmod": 1_700_000_000, "hash": ids_of(data)})
    send_all(site.proxy, "alice", data, hs["need"][:2], hs["wark"])
    before = len(site.proxy.http_log.sent)
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f)])
    page.wait_for_selector("#groups select")
    assert page.input_value("#groups select") == folder
    page.click("#go")
    wait_done(page, 1)
    chunk_posts = [h for m, u, h in site.proxy.http_log.sent[before:] if m == "POST" and "X-Up2k-Hash" in h]
    assert len(chunk_posts) == 4
    assert (site.cp.a / folder / f.name).read_bytes() == data


def test_a_network_drop_waits_and_resumes_by_itself(page, site, tmp_path):
    data = video_bytes(3 * MiB)
    f = tmp_path / "GX010002.MP4"
    f.write_bytes(data)
    dropped = {"n": 0}

    def flaky(route):
        if dropped["n"] < 2:
            dropped["n"] += 1
            route.abort("internetdisconnected")
        else:
            route.continue_()

    page.context.route(re.compile(r".*/api/upload/chunk.*"), flaky)
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f)])
    page.wait_for_selector("#groups select")
    page.click("#go")
    page.wait_for_function("document.getElementById('runBanner').textContent.indexOf('Waiting for the network') === 0", timeout=20000)
    wait_done(page, 1, timeout=90)
    assert dropped["n"] == 2
    folder = os.listdir(site.cp.a)[0]
    assert (site.cp.a / folder / f.name).read_bytes() == data


def test_a_wrong_copyparty_password_costs_one_request_and_asks_again(page, site):
    sign_in(page, site, cp_password="wrong")
    page.wait_for_selector("#cpErr:not(.hidden)")
    assert "did not accept" in page.inner_text("#cpErr")
    assert len(site.proxy.http_log.sent) == 1
    page.fill("#cpPw", "apw")
    page.click("#cpForm button[type=submit]")
    page.wait_for_selector("#app:not(.hidden)")


def test_desktop_delete_removes_only_checked_originals_and_keeps_a_changed_one(page, site):
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.evaluate("""async () => { const HEAD = """ + JS_MP4_HEAD + """;
        const root = await navigator.storage.getDirectory();
        const card = await root.getDirectoryHandle('card', {create: true});
        for (const [name, n] of [['GX010010.MP4', 2100000], ['GX010011.MP4', 1500000]]) {
            const h = await card.getFileHandle(name, {create: true});
            const w = await h.createWritable();
            const b = new Uint8Array(n); for (let i = 0; i < n; i++) { b[i] = (i * 7 + n) & 255; } b.set(HEAD, 0);
            await w.write(b); await w.close();
        }
        window.__card = card;
        await window.__bridgeUploadTest.takeDirectory(card);
    }""")
    page.wait_for_selector("#groups select")
    assert page.is_visible("#optDelete")
    page.check("#optDelete")
    page.click("#go")
    wait_done(page, 2)
    # one original is changed after the upload: it must be kept
    page.evaluate("""async () => { const h = await window.__card.getFileHandle('GX010011.MP4');
        const w = await h.createWritable({keepExistingData: true}); await w.write({type: 'write', position: 100, data: new Uint8Array([1, 2, 3])}); await w.close(); }""")
    site.routes.status_of = lambda uid, rel, size: {"stage": "imported", "detail": "", "immich_type": True}
    page.wait_for_function("document.getElementById('files').textContent.indexOf('original deleted') >= 0", timeout=30000)
    page.wait_for_function("document.getElementById('files').textContent.indexOf('Original kept') >= 0", timeout=30000)
    left = page.evaluate("async () => { const out = []; for await (const k of window.__card.keys()) { out.push(k); } return out; }")
    assert left == ["GX010011.MP4"]
    recs = {r["filename"]: r for r in site.proxy.receipts.list("alice")}
    assert recs["GX010010.MP4"]["source_deleted"] == 1 and recs["GX010010.MP4"]["source_checked"] == 1
    assert recs["GX010011.MP4"]["source_deleted"] == 0
    kept = [l for l in page.inner_text("#files").split("\n") if "Original kept" in l]
    print("KEPT:", kept)
    assert kept and ("changed" in kept[0] or "no longer matches" in kept[0])


def test_delete_waits_for_immich(page, site):
    """Safe = on copyparty AND (in Immich, or a type Immich does not take). Until then nothing is deleted."""
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.evaluate("""async () => {
        const root = await navigator.storage.getDirectory();
        const card = await root.getDirectoryHandle('card2', {create: true});
        const h = await card.getFileHandle('GX010020.MP4', {create: true});
        const b = new Uint8Array(300000).fill(9); b.set(""" + JS_MP4_HEAD + """, 0);
        const w = await h.createWritable(); await w.write(b); await w.close();
        window.__card = card; await window.__bridgeUploadTest.takeDirectory(card);
    }""")
    page.wait_for_selector("#groups select")
    page.check("#optDelete")
    page.click("#go")
    wait_done(page, 1)
    site.routes.status_of = lambda uid, rel, size: {"stage": "on_nas", "detail": "", "immich_type": True}
    time.sleep(5)
    left = page.evaluate("async () => { const out = []; for await (const k of window.__card.keys()) { out.push(k); } return out; }")
    assert left == ["GX010020.MP4"]


@pytest.mark.parametrize("width", [360, 554, 820, 1090])
def test_the_page_fits_phone_widths(browser, site, tmp_path, width):
    files = camera_files(tmp_path)
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    pg = ctx.new_page()
    sign_in(pg, site)
    pg.wait_for_selector("#app:not(.hidden)")
    pg.set_input_files("#fileIn", [str(f) for f in files])
    pg.wait_for_selector("#groups select")
    pg.click("#go")
    wait_done(pg, 3)
    pg.evaluate("document.getElementById('setCard').open = true")
    fits = pg.evaluate("""() => { const w = document.documentElement.clientWidth;
        const wide = [...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > w + 1 && e.offsetParent !== null)
            .map(e => e.tagName + '#' + e.id + '.' + e.className);
        return {scroll: document.documentElement.scrollWidth, client: w, wide: wide.slice(0, 5)}; }""")
    assert fits["scroll"] <= fits["client"], fits
    assert not fits["wide"], fits
    ctx.close()


def test_the_admin_uploads_for_the_chosen_person_with_the_bridge_token(page, site, tmp_path):
    f = tmp_path / "GX010030.MP4"
    f.write_bytes(video_bytes(100_000))
    page.goto(site.base + "/upload")
    page.evaluate("localStorage.setItem('bridgeToken', 'admin-token')")
    page.goto(site.base + "/upload?user=bob")
    page.wait_for_selector("#cplogin:not(.hidden)")
    assert "Bob" in page.inner_text("#who") and page.inner_text("#cpVol") == "/bob"
    page.fill("#cpPw", "bpw")
    page.click("#cpForm button[type=submit]")
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f)])
    page.wait_for_selector("#groups select")
    page.click("#go")
    wait_done(page, 1)
    folder = os.listdir(site.cp.b)[0]
    assert (site.cp.b / folder / f.name).read_bytes() == f.read_bytes() and not os.listdir(site.cp.a)


def test_screenshots_for_review(browser, site, tmp_path):
    """Not an assertion test: saves screenshots of the page mid-run (phone and desktop) into the pytest tmp folder."""
    out = os.environ.get("UPLOAD_SHOTS")
    if not out:
        pytest.skip("set UPLOAD_SHOTS=<folder> to save screenshots")
    for w in (360, 1000):
        (tmp_path / str(w)).mkdir()
        files = camera_files(tmp_path / str(w))
        ctx = browser.new_context(viewport={"width": w, "height": 1400})
        pg = ctx.new_page()
        sign_in(pg, site)
        pg.wait_for_selector("#app:not(.hidden)")
        pg.set_input_files("#fileIn", [str(f) for f in files])
        pg.wait_for_selector("#groups select")
        pg.screenshot(path=os.path.join(out, f"plan-{w}.png"), full_page=True)
        pg.click("#go")
        wait_done(pg, 3)
        site.routes.status_of = lambda uid, rel, size: {"stage": "imported", "detail": "", "immich_type": True}
        pg.wait_for_selector("#safeCard:not(.hidden)", timeout=30000)
        pg.screenshot(path=os.path.join(out, f"done-{w}.png"), full_page=True)
        site.routes.status_of = None
        ctx.close()


# ------------------------------------------------------- the installable web app (PWA) + Android share target ---------


@pytest.fixture
def real_site(tmp_path, cp):
    """The real server.py with uploads on (and a second one with uploads off)."""
    import threading

    from bridge.config import Config
    from bridge.server import serve
    from bridge.state import StateStore
    from bridge.upload_api import UploadRoutes
    from bridge.upload_proxy import UploadProxy, UploadStore
    from bridge.upload_receipts import Receipts
    from bridge.worker import ImportWorker
    from tests.test_upload_proxy import FakeImmich

    immich = FakeImmich()
    cfg = Config(immich_url=immich.url, api_key="k", watch_dirs=[str(tmp_path)], state_db=str(tmp_path / "state.db"),
                 token="admin-token", bind_host="127.0.0.1", bind_port=0)
    worker = ImportWorker(cfg, StateStore(cfg.state_db), object(), {"jpg"})
    worker.immich_user = {"id": "user-a", "name": "Alice"}
    proxy = UploadProxy(cp.url, UploadStore(str(tmp_path / "u.json")), receipts=Receipts(str(tmp_path / "r.db")))
    routes = UploadRoutes(proxy, lambda: cfg.immich_url, lambda: True, [], lambda uid: {"name": "Alice", "cp_logins": ["alice"]})
    servers = {}
    for key, up in (("on", routes), ("off", None)):
        httpd = serve(cfg, worker.state if hasattr(worker, "state") else StateStore(cfg.state_db), worker, uploads=up)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers[key] = httpd
    yield type("Real", (), {"on": f"http://127.0.0.1:{servers['on'].server_port}",
                            "off": f"http://127.0.0.1:{servers['off'].server_port}", "cp": cp})
    for s in servers.values():
        s.shutdown()
        s.server_close()
    immich.close()


def test_the_bridge_is_an_installable_app_with_a_share_target_when_uploads_are_on(browser, real_site):
    import requests as rq

    on = rq.get(real_site.on + "/manifest.webmanifest", timeout=10).json()
    off = rq.get(real_site.off + "/manifest.webmanifest", timeout=10).json()
    assert on["start_url"] == "/" and on["display"] == "standalone" and on["share_target"]["action"] == "/upload/share"
    assert on["shortcuts"][0]["url"] == "/upload"
    assert "share_target" not in off and "shortcuts" not in off
    for icon in on["icons"]:
        assert rq.get(real_site.on + icon["src"], timeout=10).headers["Content-Type"] == "image/png"
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(real_site.on + "/")
    pg.evaluate("navigator.serviceWorker.ready")
    cdp = ctx.new_cdp_session(pg)
    errors = cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
    assert errors == [], errors  # Chrome itself says the page can be installed
    ctx.close()


def test_android_share_lands_on_the_upload_page_ready_to_plan(browser, real_site, tmp_path):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(real_site.on + "/upload")
    pg.evaluate("navigator.serviceWorker.ready")
    pg.reload()  # now controlled by the service worker, as an installed app is
    pg.wait_for_function("!!navigator.serviceWorker.controller")
    # what Android does on Share -> Immich Bridge: a multipart POST of the files to the share target
    pg.evaluate("""async () => { const fd = new FormData();
        const b = new Uint8Array(4000).fill(5); b.set(""" + JS_MP4_HEAD + """, 0);
        fd.append('files', new File([b], 'GX010040.MP4', {type: 'video/mp4', lastModified: 1700000000000}));
        await fetch('/upload/share', {method: 'POST', body: fd}); }""")
    pg.goto(real_site.on + "/upload?share=1")
    pg.fill("#email", "alice@example.test")
    pg.fill("#password", "pw-a")
    pg.click("#signinForm button[type=submit]")
    pg.wait_for_selector("#cplogin:not(.hidden)")
    pg.fill("#cpPw", "apw")
    pg.click("#cpForm button[type=submit]")
    pg.wait_for_selector("#groups select")
    assert "GX010040.MP4" in pg.inner_text("#groups") and "share" not in pg.url
    pg.click("#go")
    pg.wait_for_function("document.getElementById('runSum').textContent.indexOf('1 done') === 0", timeout=30000)
    folder = os.listdir(real_site.cp.a)[0]
    assert (real_site.cp.a / folder / "GX010040.MP4").read_bytes() == MP4_HEAD + bytes([5]) * (4000 - len(MP4_HEAD))
    ctx.close()


def test_a_share_before_the_app_was_opened_says_share_again(browser, real_site):
    import requests as rq

    r = rq.post(real_site.on + "/upload/share", files={"files": ("x.jpg", b"x")}, allow_redirects=False, timeout=10)
    assert r.status_code == 303 and r.headers["Location"] == "/upload?share=lost"
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(real_site.on + "/upload?share=lost")
    pg.fill("#email", "alice@example.test")
    pg.fill("#password", "pw-a")
    pg.click("#signinForm button[type=submit]")
    pg.wait_for_selector("#cplogin:not(.hidden)")
    pg.fill("#cpPw", "apw")
    pg.click("#cpForm button[type=submit]")
    pg.wait_for_function("document.getElementById('runBanner').textContent.indexOf('Nothing arrived from the share') === 0")
    ctx.close()


# ---- a sign-in gate (forward-auth proxy) in front of the bridge whose session ends -----------------------------------


def gate(page, state, how):
    """While state["out"]: every bridge API call is answered by the gate, as a redirect to another site or a 401."""

    def answer(route):
        if not state["out"]:
            route.continue_()
            return
        state["n"] += 1
        if how == "redirect":
            route.fulfill(status=302, headers={"Location": "https://gate.example.test/login"})
        else:
            route.fulfill(status=401, headers={"x-tinyauth-location": "https://gate.example.test/login"})

    page.context.route(re.compile(r".*/api/.*"), answer)


@pytest.mark.parametrize("how", ["redirect", "401"])
def test_a_gate_session_ending_mid_upload_keeps_the_files_and_resumes(page, site, tmp_path, how):
    state = {"out": False, "n": 0}
    gate(page, state, how)
    data = video_bytes(3 * MiB)
    f = tmp_path / "GX010003.MP4"
    f.write_bytes(data)
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    page.set_input_files("#fileIn", [str(f)])
    page.wait_for_selector("#groups select")
    page.evaluate("window.stillHere = 1")
    state["out"] = True
    page.click("#go")
    page.wait_for_function("document.getElementById('runBanner').textContent.indexOf('press Resume') > 0", timeout=30000)
    assert page.evaluate("window.stillHere") == 1  # no reload: the chosen file would be lost
    assert page.get_attribute("#runBanner a", "target") == "_blank"
    assert page.evaluate("localStorage.getItem('immichUploadToken')")  # the gate's 401 is not the bridge's
    state["out"] = False
    page.click("#resume")
    wait_done(page, 1)
    assert (site.cp.a / os.listdir(site.cp.a)[0] / f.name).read_bytes() == data
    assert not page.is_visible("#runBanner") and not page.errors


def test_a_gate_session_ending_with_nothing_chosen_reloads_once(page, site):
    state = {"out": False, "n": 0}
    gate(page, state, "redirect")
    sign_in(page, site)
    page.wait_for_selector("#app:not(.hidden)")
    loads = []
    page.on("load", lambda p: loads.append(1))
    state["out"] = True
    page.reload()
    page.wait_for_timeout(2500)
    assert len(loads) == 2 and state["n"] == 2  # the reload above plus one of its own, never a loop
    assert page.is_visible("#runBanner a")


# ---- the sign-in proxy says who the person is ------------------------------------------------------------------------


def through_the_proxy(page, email):
    page.context.route(re.compile(r".*/api/.*"), lambda r: r.continue_(headers={**r.request.headers, "remote-email": email}))


def test_house_sign_in_opens_ready_to_upload_with_no_password_form(page, house_site, tmp_path):
    site = house_site
    page.goto(site.base + "/healthz")
    page.evaluate("localStorage.setItem('immichUploadToken', 'left-from-before')")
    through_the_proxy(page, "alice@example.test")
    files = camera_files(tmp_path)
    page.goto(site.base + "/upload")
    page.wait_for_selector("#app:not(.hidden)")
    for hidden in ("#signin", "#cplogin", "#signOut"):
        assert not page.is_visible(hidden)
    assert page.evaluate("localStorage.getItem('immichUploadToken')") is None
    assert "hidden" in page.get_attribute("#cpChange", "class") and page.inner_text("#who") == "Alice"
    page.set_input_files("#fileIn", [str(f) for f in files])
    page.wait_for_selector("#groups select")
    page.click("#go")
    wait_done(page, 3)
    assert sorted(os.listdir(site.cp.a / "2026-05-02 X4")) == sorted(f.name for f in files) and not page.errors


def test_house_account_that_is_not_set_up_is_told_so(page, house_site):
    through_the_proxy(page, "stranger@example.test")
    page.goto(house_site.base + "/upload")
    page.wait_for_selector("#runBanner:not(.hidden)")
    assert "not set up" in page.inner_text("#runBanner")
    assert not page.is_visible("#signin") and not page.is_visible("#app")
