"""Automatic correction: only strong evidence changes anything, and only in Immich."""

import os
import time
from datetime import datetime, timedelta

import pytest

from bridge.autofix import AutoFix, evaluate
from bridge.state import StateStore
from tests.test_geofix import KYOTO, LISBON, asset, rig  # noqa: F401

CLIP = "00000000-0000-4000-8000-000000009999"


def ref(minutes, where=KYOTO):
    return {"id": f"r{minutes}", "utc": datetime(2026, 5, 1, 5, 0) + timedelta(minutes=minutes), "lat": where[0], "lon": where[1], "zone": "Asia/Tokyo"}


NOW = datetime(2026, 5, 1, 5, 0)


def test_two_agreeing_photos_are_enough():
    best, why = evaluate(NOW, [ref(-20), ref(25)])
    assert best["id"] == "r-20" and why == ""


def test_one_photo_counts_only_when_close():
    assert evaluate(NOW, [ref(8)])[0] is not None
    best, why = evaluate(NOW, [ref(25)])
    assert best is None and "only one" in why


def test_nothing_within_the_window_changes_nothing():
    best, why = evaluate(NOW, [ref(47), ref(-90)])
    assert best is None and "no geotagged" in why


def test_photos_in_different_places_mean_travelling():
    best, why = evaluate(NOW, [ref(-10), ref(10, LISBON)])
    assert best is None and "disagree" in why


@pytest.fixture
def auto(rig, tmp_path):  # noqa: F811
    state = StateStore(str(tmp_path / "state.db"))
    fix = AutoFix(str(tmp_path / "autofix.db"), rig.gf, state, rig.client)

    def imported(path, tags_exif=None):
        st = os.stat(path)
        state.record_success(path, st.st_size, st.st_mtime, "a" * 40, "imported", CLIP)
        rig.stub.assets.append({"id": CLIP, "fileCreatedAt": "2020-01-01T00:00:00.000Z", "localDateTime": "2020-01-01T00:00:00.000Z",
                                "exifInfo": tags_exif or {"latitude": None, "longitude": None, "dateTimeOriginal": "2026-05-01T05:20:00.000Z"}})
    yield fix, imported, state
    fix.close()
    state.close()


def test_a_clip_with_a_known_instant_gets_the_place_and_keeps_its_instant(rig, auto):  # noqa: F811
    fix, imported, _ = auto
    # camera still on UTC-4; the true instant 05:20 UTC is between the Kyoto phone photos
    imported(rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"}))
    assert fix.run_once() == {"applied": 1}
    aid, fields = rig.stub.asset_updates[0]
    assert aid == CLIP and (fields["latitude"], fields["longitude"]) == KYOTO
    assert fields["dateTimeOriginal"] == "2026-05-01T14:20:00+09:00"  # same instant, Kyoto's local time
    row = fix.describe()["applied"][0]
    assert row["old_time"] == "2026-05-01T05:20:00.000Z" and row["zone"] == "Asia/Tokyo"
    assert fix.run_once() == {}  # done once


def test_a_clock_with_no_zone_is_left_for_review(rig, auto):  # noqa: F811
    fix, imported, _ = auto
    imported(rig.add("Trip/GX010001.MP4", {"CreateDate": "2026:05:01 14:03:22", "Model": "HERO11 Black"}))
    assert fix.run_once() == {"review": 1, "clock review": 1}  # no image model in this rig: the clock stays unknown
    assert not rig.stub.__dict__.get("asset_updates")
    assert "no time zone" in fix.describe()["review"][0]["reason"]
    assert "no image model" in fix.describe()["clocks"][0]["reason"]


def test_an_asset_that_already_has_a_place_is_never_touched(rig, auto):  # noqa: F811
    fix, imported, _ = auto
    imported(rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"}),
             {"latitude": KYOTO[0], "longitude": KYOTO[1], "dateTimeOriginal": "2026-05-01T05:20:00.000Z"})
    rig.stub.assets[-1].update(fileCreatedAt="2026-05-01T05:20:00.000Z", localDateTime="2026-05-01T14:20:00.000Z")  # as Immich shows it
    assert fix.run_once() == {"has_place": 1}
    assert not rig.stub.__dict__.get("asset_updates")


def test_files_immich_already_had_are_never_corrected(rig, auto):  # noqa: F811
    fix, _, state = auto
    path = rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"})
    st = os.stat(path)
    state.record_success(path, st.st_size, st.st_mtime, "a" * 40, "duplicate", CLIP)
    assert fix.run_once() == {}


def test_the_page_can_read_the_result_and_start_a_pass(rig, auto, tmp_path):  # noqa: F811
    import threading

    from bridge.config import Config
    from bridge.logbuffer import RingLogHandler
    from bridge.server import serve
    from bridge.settings import SettingsStore
    from bridge.worker import ImportWorker
    from tests.test_webapi import TOKEN, call

    fix, imported, state = auto
    imported(rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"}))
    rig.gf.autofix = fix
    cfg = Config(immich_url=rig.stub.url, api_key="key", watch_dirs=[str(rig.root)], state_db=str(tmp_path / "state.db"),
                 settings_file=str(tmp_path / "settings.json"), browse_roots=[str(rig.root)], token=TOKEN, bind_host="127.0.0.1", bind_port=0)
    worker = ImportWorker(cfg, state, rig.client, {"mp4"})
    httpd = serve(cfg, state, worker, SettingsStore(cfg, cfg.settings_file, cfg.browse_roots), RingLogHandler(50), geofix=rig.gf)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        assert call(base, "POST", "/api/geofix/auto/run", {})[0] == 200
        end = time.time() + 5
        while time.time() < end and call(base, "GET", "/api/geofix/auto")[1]["counts"].get("applied") != 1:
            time.sleep(0.05)
        assert call(base, "GET", "/api/geofix/auto")[1]["counts"] == {"applied": 1}
        assert call(base, "GET", "/api/geofix/auto", token=None)[0] in (401, 403)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_nothing_is_changed_while_immich_is_overloaded(rig, auto, monkeypatch):  # noqa: F811
    from bridge.pressure import PRESSURE

    fix, imported, _ = auto
    imported(rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"}))
    monkeypatch.setattr(PRESSURE, "busy", True)
    assert fix.run_once() == {"held (Immich busy)": 1}
    assert not rig.stub.__dict__.get("asset_updates")


def test_clips_still_without_a_zone_do_not_hide_the_zone_of_the_phone_pictures(rig, auto):  # noqa: F811
    fix, imported, state = auto
    imported(rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"}))
    sibling = "99999999-9999-9999-9999-999999999999"
    rig.stub.assets.append({"id": sibling, "fileCreatedAt": "2026-05-01T05:21:00.000Z", "localDateTime": "2026-05-01T05:21:00.000Z",
                            "exifInfo": {"timeZone": "UTC"}})
    fix._save(sibling, "/x/b.mp4", "review", "", basis="file")  # proven instant, no zone yet: says nothing about the zone
    assert fix._zone_nearby(datetime(2026, 5, 1, 5, 20), CLIP) == fix._zone_nearby(datetime(2026, 5, 1, 5, 20), sibling) != ""


def test_a_file_moved_after_import_is_still_corrected(rig, auto):  # noqa: F811
    fix, imported, state = auto
    old = rig.add("Trip/Ultra/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"})
    imported(old)
    new = rig.add("Trip/VID_20260501_012000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"})
    os.remove(old)
    st = os.stat(new)
    state.record_success(new, st.st_size, st.st_mtime, "a" * 40, "duplicate", CLIP)
    assert fix.run_once() == {"applied": 1}


def test_a_clip_with_no_way_to_know_its_zone_is_counted(rig, auto):  # noqa: F811
    fix, imported, _ = auto
    imported(rig.add("Far/VID_20200101_120000_001.mp4", {"CreateDate": "2020:01:01 00:00:00"}),
             {"latitude": None, "longitude": None, "timeZone": "UTC", "dateTimeOriginal": "2020-01-01T00:00:00.000Z"})
    assert fix.run_once() == {"review": 1}
    out = fix.describe()
    assert out["no_zone"] == 1 and out["no_zone_files"] == ["VID_20200101_120000_001.mp4"]


def test_the_stated_zone_counts_even_while_immich_still_reports_the_old_local_time(rig, auto):  # noqa: F811
    fix, _, _ = auto
    rig.stub.assets[:] = [{"id": "a" * 36, "fileCreatedAt": "2026-05-01T05:00:00.000Z", "localDateTime": "2026-05-01T05:00:00.000Z",
                           "exifInfo": {"timeZone": "UTC+9"}}]
    assert fix._zone_nearby(datetime(2026, 5, 1, 5, 20), CLIP) == "UTC+09:00"


def test_an_unknown_zone_is_retried_sooner_than_other_reviews(rig, auto):  # noqa: F811
    fix, imported, _ = auto
    imported(rig.add("Far/VID_20200101_120000_001.mp4", {"CreateDate": "2020:01:01 00:00:00"}),
             {"latitude": None, "longitude": None, "timeZone": "UTC", "dateTimeOriginal": "2020-01-01T00:00:00.000Z"})
    fix.run_once()
    assert fix._todo() == []
    with fix._lock:
        fix._db.execute("UPDATE autofix SET checked_at = checked_at - 3600")
    assert len(fix._todo()) == 1
