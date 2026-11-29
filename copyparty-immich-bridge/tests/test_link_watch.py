"""Imported shared links stay watched: read again for files added later, until the link itself stops working."""

import os
import sqlite3
import threading

import pytest
import requests

from bridge.links import LinkImports, Person
from bridge.server import serve
from tests.test_links import JPEG, TOKEN, FakeClient, Resp, api, call  # noqa: F401 - api is a fixture
from tests.stub_immich import StubImmich  # noqa: F401

FOLDER = "1AbCdEfGhIjKlMnOp"
H = 3600


class FakeDrive:
    """A Drive folder as Google's embedded folder view shows it; files come from drive.usercontent by id."""

    def __init__(self, names):
        self.files = dict(names)  # id -> name
        self.status, self.raise_net, self.calls = 200, False, []

    def page(self):
        rows = "".join(f'<div class="flip-entry" id="entry-{i}"><div class="flip-entry-title">{n}</div></div>'
                       for i, n in self.files.items())
        return f"<html><head><title>Family trip</title></head><body>{rows}</body></html>"

    def get(self, url, headers=None, timeout=None, stream=False):
        self.calls.append(url)
        if self.raise_net:
            raise requests.ConnectionError("network is down")
        if "embeddedfolderview" in url:
            return Resp(url, status=self.status, text=self.page() if self.status == 200 else "")
        for i, n in self.files.items():
            if f"id={i}&" in url:
                return Resp(url, body=JPEG + i.encode(), headers={"Content-Type": "image/jpeg",
                                                                   "Content-Disposition": f'attachment; filename="{n}"'})
        return Resp(url, status=404)


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def rig(tmp_path, drive, can=lambda: True, uid="main"):
    folder = tmp_path / "watch" / "sam-0000"
    folder.mkdir(parents=True, exist_ok=True)
    queued, events, clock = [], [], Clock()
    person = Person(uid, str(folder), lambda p, s: queued.append(os.path.basename(p)) or True, FakeClient(), None)
    li = LinkImports(str(tmp_path / "links.db"), lambda u: person if u == uid else None, session_factory=lambda: drive,
                     clock=clock, recheck_s=lambda: 6 * H, can_check=can, on_event=lambda lv, m: events.append((lv, m)))
    return li, person, queued, events, clock


def first_import(li):
    from tests.test_links import wait_job
    return wait_job(li, li.start(f"https://drive.google.com/drive/folders/{FOLDER}?usp=sharing", "Family trip", "main")["id"])


def test_a_file_added_to_the_link_later_is_imported_into_the_same_album_at_the_next_check(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg", "id2bbbb": "IMG_0002.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    job = first_import(li)
    assert job["done"] == 2 and job["watching"] and job["next_check"] == clock.t + 6 * H
    drive.files["id3cccc"] = "IMG_0003.jpg"  # someone adds a photo to the shared folder afterwards
    assert li.check_due() == 0  # not due yet
    clock.t += 6 * H
    assert li.check_due() == 1
    j = li.job(job["id"])
    assert (j["state"], j["total"], j["done"], j["found_later"], j["last_found"]) == ("finished", 3, 3, 1, 1)
    assert queued == ["IMG_0001.jpg", "IMG_0002.jpg", "IMG_0003.jpg"]
    assert sorted(os.listdir(os.path.join(person.folder, "Family trip"))) == ["IMG_0001.jpg", "IMG_0002.jpg", "IMG_0003.jpg"]
    assert j["link"] == "ok" and j["checked"] == clock.t and events == [("info", f"shared link {job['id']}: 1 new file(s) found and queued for Immich")]


def test_nothing_new_downloads_nothing_and_a_file_whose_nas_copy_was_tidied_is_not_fetched_again(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    job = first_import(li)
    os.remove(os.path.join(person.folder, "Family trip", "IMG_0001.jpg"))  # the tidy-up deleted the NAS copy
    drive.calls.clear()
    clock.t += 6 * H
    li.check_due()
    assert [c for c in drive.calls if "usercontent" in c] == [] and queued == ["IMG_0001.jpg"]
    j = li.job(job["id"])
    assert (j["found_later"], j["last_found"], j["link"]) == (0, 0, "ok") and events == []


def test_a_file_that_failed_is_tried_again_at_the_next_check(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg", "id2bbbb": "IMG_0002.jpg"})
    real_get = drive.get
    drive.get = lambda url, **kw: Resp(url, status=500) if "id=id2bbbb&" in url else real_get(url, **kw)
    li, person, queued, events, clock = rig(tmp_path, drive)
    job = first_import(li)
    assert (job["done"], job["failed"]) == (1, 1)
    drive.get = real_get
    clock.t += 6 * H
    li.check_due()
    j = li.job(job["id"])
    assert (j["done"], j["failed"], j["total"]) == (2, 0, 2) and queued == ["IMG_0001.jpg", "IMG_0002.jpg"]


def test_watching_stops_only_after_the_link_says_nothing_is_shared_for_a_day(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    drive.status = 404  # the owner stopped sharing the folder
    for n in (1, 2, 3, 4):
        clock.t += 6 * H
        li.check_due()
        j = li.job(jid)
        assert j["watching"] and j["link"] == "failing" and j["gone_checks"] == n  # 4 checks span 18 h: not a day yet
    clock.t += 6 * H
    li.check_due()
    j = li.job(jid)
    assert not j["watching"] and j["link"] == "gone" and "stopped working" in j["watch_end"] and "HTTP 404" in j["watch_end"]
    assert events[-1][0] == "warn" and "stopped working" in events[-1][1]
    clock.t += 6 * H
    assert li.check_due() == 0  # no longer read


def test_one_good_answer_resets_the_count_of_failing_checks(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    drive.status = 404
    for _ in range(3):
        clock.t += 6 * H
        li.check_due()
    drive.status = 200
    clock.t += 6 * H
    li.check_due()
    j = li.job(jid)
    assert j["link"] == "ok" and j["gone_checks"] == 0 and j["gone_since"] is None and j["watching"]


def test_a_network_problem_never_ends_the_watching(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    drive.raise_net = True
    for _ in range(10):  # 60 hours offline
        clock.t += 6 * H
        li.check_due()
    j = li.job(jid)
    assert j["watching"] and j["link"] == "unreachable" and "network is down" in j["link_error"] and j["gone_checks"] == 0


def test_a_file_removed_from_the_link_is_counted_and_left_alone(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg", "id2bbbb": "IMG_0002.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    del drive.files["id2bbbb"]
    clock.t += 6 * H
    li.check_due()
    j = li.job(jid)
    assert j["removed"] == 1 and j["done"] == 2 and os.path.exists(os.path.join(person.folder, "Family trip", "IMG_0002.jpg"))


def test_stop_watching_and_watch_again_from_the_page(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    j = li.set_watch(jid, "main", False)
    assert not j["watching"] and j["watch_end"] == "stopped by you"
    clock.t += 6 * H
    assert li.check_due() == 0
    assert li.set_watch(jid, "someone-else", True)["watching"] is False  # only the person's own imports
    j = li.set_watch(jid, "main", True)
    assert j["watching"] and j["watch_end"] is None and li.check_due() == 1  # due at once


def test_nothing_is_read_while_imports_are_paused_or_immich_is_busy_or_rechecks_are_off(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    busy = [True]
    li, person, queued, events, clock = rig(tmp_path, drive, can=lambda: not busy[0])
    first_import(li)
    clock.t += 6 * H
    assert li.check_due() == 0
    busy[0] = False
    li._recheck_s = lambda: 0
    assert li.check_due() == 0


def test_an_import_from_before_item_keys_were_kept_adopts_what_the_link_holds_now(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg", "id2bbbb": "IMG_0002.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    jid = first_import(li)["id"]
    db = sqlite3.connect(str(tmp_path / "links.db"))
    db.execute("UPDATE files SET key=NULL")  # what 0.10/0.11 stored
    db.commit()
    drive.calls.clear()
    clock.t += 6 * H
    li.check_due()
    assert [c for c in drive.calls if "usercontent" in c] == []  # nothing downloaded twice
    drive.files["id3cccc"] = "IMG_0003.jpg"
    clock.t += 6 * H
    li.check_due()
    assert li.job(jid)["found_later"] == 1 and queued[-1] == "IMG_0003.jpg"


def test_the_summary_for_mqtt_has_counts_and_no_album_names(tmp_path):
    drive = FakeDrive({"id1aaaa": "IMG_0001.jpg"})
    li, person, queued, events, clock = rig(tmp_path, drive)
    first_import(li)
    s = li.summary()
    assert (s["imports"], s["watching"], s["link_ok"], s["stopped"], s["found_later"]) == (1, 1, 1, 0, 0)
    assert s["last_check"].endswith("Z") and "Family" not in str(s)


def test_the_page_can_stop_watching_and_check_now_only_for_the_persons_own_imports(api):
    base, li, person = api
    auth = {"X-Bridge-Token": TOKEN}
    code, job = call(base, "POST", "/api/links/import", {"url": "https://photos.app.goo.gl/abc"}, auth)
    from tests.test_links import wait_job
    wait_job(li, job["id"])
    code, j = call(base, "POST", "/api/links/watch", {"id": job["id"], "watch": False}, auth)
    assert code == 200 and j["watching"] is False
    assert call(base, "POST", "/api/links/watch", {"id": job["id"], "watch": "no"}, auth)[0] == 400
    assert call(base, "POST", "/api/links/watch", {"id": "nope", "watch": True}, auth)[0] == 404
    assert call(base, "POST", "/api/links/check", {"id": job["id"]}, auth)[0] == 202
    assert call(base, "POST", "/api/links/check", {"id": job["id"]})[0] == 401
    code, listing = call(base, "GET", "/api/links", None, auth)
    assert "watching" in listing["jobs"][0] and "url" not in listing["jobs"][0]
