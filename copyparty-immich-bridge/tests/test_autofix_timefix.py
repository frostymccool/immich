"""Time corrections that the file and its neighbours prove (a DJI name, a camera left on another zone), and the note
and tag every corrected picture gets in Immich."""

import os
from datetime import datetime, timezone

from bridge import autofix as af
from bridge.autofix import NO_ZONE, NOTE, shown_time, with_note
from tests.test_autofix_clock import auto, updates  # noqa: F401
from tests.test_geofix import rig  # noqa: F401

TAG = "Bridge/Date-time fixed"


def written_at(path, utc: datetime):
    """The second the camera wrote the file (kept through the upload as its modified time)."""
    stamp = utc.replace(tzinfo=timezone.utc).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def description_of(rig, aid):  # noqa: F811
    return updates(rig, note=True)[aid].get("description")


# ---------------------------------------------------------------------------------------------- the note


def test_the_note_goes_below_any_description_and_keeps_the_first_wrong_time():
    a = "2026-06-10 12:52:36 (no time zone)"
    assert with_note(None, a, "B") == f"{NOTE}{a} to B"
    assert with_note("Lake house\nwith the dog", a, "B") == f"Lake house\nwith the dog\n{NOTE}{a} to B"
    assert with_note("Lake house\n\n", a, "B") == f"Lake house\n{NOTE}{a} to B"
    again = with_note(f"Lake house\n{NOTE}{a} to B", "B", "C")  # corrected a second time: from the first time to the last
    assert again == f"Lake house\n{NOTE}{a} to C"
    assert shown_time("2026-06-10T12:52:36.000Z", "") == a
    assert shown_time(datetime(2026, 6, 10, 9, 52, 36), "America/Panama") == "2026-06-10 09:52:36 (America/Panama)"


def test_a_time_correction_writes_the_note_and_the_tag(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    p = rig.add("Lake/GX011688.MP4", {"CreateDate": "2026:06:10 18:00:15", "TimeZone": -300, "Make": "GoPro", "Model": "HERO12 Black"})
    aid = imported(p, datetime(2026, 6, 10, 13, 0, 15), {"description": "First swim"})
    assert fix.run_once().get("time_fixed") == 1
    assert description_of(rig, aid) == f"First swim\n{NOTE}2026-06-10 13:00:15 (UTC) to 2026-06-10 13:00:15 (UTC-05:00)"
    assert rig.stub.tagged == [(TAG, aid)]
    logged = fix._db.execute("SELECT old, new FROM changes WHERE asset_id=? AND field='description'", (aid,)).fetchone()
    assert logged[0] == "First swim" and logged[1].startswith("First swim\n" + NOTE)  # undo values kept
    assert fix.note_earlier() == 0  # already noted: never written twice


def test_a_key_that_may_not_tag_does_not_stop_the_correction(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    rig.stub.forbid_tags = True
    p = rig.add("Lake/GX011689.MP4", {"CreateDate": "2026:06:10 18:00:15", "TimeZone": -300, "Model": "HERO12 Black"})
    aid = imported(p, datetime(2026, 6, 10, 13, 0, 15))
    assert fix.run_once().get("time_fixed") == 1
    assert updates(rig)[aid] == {"dateTimeOriginal": "2026-06-10T13:00:15-05:00"} and not rig.stub.__dict__.get("tagged")


def test_no_tag_when_the_tag_name_is_empty(rig, auto, monkeypatch):  # noqa: F811
    fix, imported, seed, _ = auto
    monkeypatch.setattr(af, "TIME_TAG", "")
    p = rig.add("Lake/GX011690.MP4", {"CreateDate": "2026:06:10 18:00:15", "TimeZone": -300, "Model": "HERO12 Black"})
    imported(p, datetime(2026, 6, 10, 13, 0, 15))
    assert fix.run_once().get("time_fixed") == 1 and not rig.stub.__dict__.get("tags")


def test_a_place_alone_gets_no_note_and_no_tag(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    # the instant and the zone Immich shows are right; only the place is missing (Kyoto phone photos around it)
    p = rig.add("Trip/VID_20260501_142000_002.mp4", {"CreateDate": "2026:05:01 05:20:00"})
    aid = imported(p, datetime(2026, 5, 1, 5, 20))
    rig.stub.assets[-1]["localDateTime"] = "2026-05-01T14:20:00.000Z"
    rig.stub.assets[-1]["exifInfo"]["timeZone"] = "Asia/Tokyo"
    assert fix.run_once() == {"applied": 1}
    assert "latitude" in updates(rig)[aid] and description_of(rig, aid) is None and not rig.stub.__dict__.get("tagged")


def test_corrections_made_before_the_note_existed_get_it_later(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    p = rig.add("Lake/GX011691.MP4", {"CreateDate": "2026:06:10 18:00:15", "TimeZone": -300, "Model": "HERO12 Black"})
    aid = imported(p, datetime(2026, 6, 10, 13, 0, 15), {"description": "Kayak"})
    rig.stub.assets[-1]["localDateTime"] = "2026-06-10T08:00:15.000Z"  # as an older bridge left it: corrected, no note
    rig.stub.assets[-1]["exifInfo"]["timeZone"] = "UTC-05:00"
    fix._log_change(aid, "dateTimeOriginal", "2026-06-10T18:00:15+00:00", "2026-06-10T13:00:15-05:00", "clock read from the file")
    fix._log_change("gone-from-immich", "dateTimeOriginal", None, "2026-06-10T13:00:15-05:00", "clock read from the file")
    assert fix.note_earlier() == 1
    assert description_of(rig, aid) == f"Kayak\n{NOTE}2026-06-10 18:00:15 (UTC) to 2026-06-10 08:00:15 (UTC-05:00)"
    assert rig.stub.tagged == [(TAG, aid)]
    assert fix.note_earlier() == 0


# ---------------------------------------------------------------------------------------------- DJI names


def test_a_dji_name_hours_from_its_tag_gives_the_true_instant_and_the_zone(rig):  # noqa: F811
    osmo = rig.add("Party/CAM_20260610144013_0001_D.MP4", {"CreateDate": "2026:06:10 22:40:14"})  # name local, tag UTC
    drone = rig.add("Party/DJI_20260610144013_0002_D.MP4", {"CreateDate": "2026:06:10 14:40:13"})  # tag = name: no proof
    odd = rig.add("Party/CAM_20260610144013_0003_D.MP4", {"CreateDate": "2026:06:10 22:47:00"})  # not a real zone
    a, b, c = (rig.gf._read_metadata([p])[0] for p in (osmo, drone, odd))
    assert (a["taken"], a["offset_min"]) == (datetime(2026, 6, 10, 14, 40, 13), -480)
    assert (b["taken"], b["offset_min"]) == (datetime(2026, 6, 10, 14, 40, 13), None)
    assert (c["taken"], c["offset_min"]) == (datetime(2026, 6, 10, 22, 47), None)


def test_a_dji_clip_immich_shows_at_its_end_time_in_utc_is_corrected(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    p = rig.add("Party/CAM_20260610165620_0002_D.MP4", {"CreateDate": "2026:06:10 23:56:22"})  # camera on UTC-7
    aid = imported(p, datetime(2026, 6, 11, 0, 15, 12))  # Immich shows when the recording ENDED, as UTC
    rig.stub.assets[-1]["exifInfo"]["dateTimeOriginal"] = None
    assert fix.run_once().get("time_fixed") == 1
    assert updates(rig)[aid] == {"dateTimeOriginal": "2026-06-10T16:56:20-07:00"}
    assert description_of(rig, aid) == f"{NOTE}2026-06-11 00:15:12 (UTC) to 2026-06-10 16:56:20 (UTC-07:00)"


# ---------------------------------------------------------------------------------------------- a camera left on another zone


def luna_day(rig, imported):  # noqa: F811
    """One small camera, one folder: still on UTC-5 in the morning, set right (UTC-8) by the afternoon. Its videos
    prove each setting (name = wall clock, tag = UTC); its photos store no zone."""
    cam = {"Make": "Insta360", "Model": "Insta360 Luna Ultra"}
    for name, tag in (("VID_20260610_124438_002.mp4", "2026:06:10 17:44:38"), ("VID_20260610_165709_005.mp4", "2026:06:11 00:57:09"),
                      ("VID_20260610_220518_015.mp4", "2026:06:11 06:05:18")):
        imported(rig.add("Party/" + name, {"CreateDate": tag}), datetime.strptime(tag, "%Y:%m:%d %H:%M:%S"))
    morning = written_at(rig.add("Party/IMG_20260610_125236_003.jpg", {"DateTimeOriginal": "2026:06:10 12:52:36", **cam}),
                         datetime(2026, 6, 10, 17, 52, 40))
    evening = written_at(rig.add("Party/IMG_20260610_210444_001.jpg", {"DateTimeOriginal": "2026:06:10 21:04:44", **cam}),
                         datetime(2026, 6, 11, 5, 4, 48))
    return morning, evening


def test_photos_follow_the_zone_their_camera_was_on_at_that_time_of_day(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    morning, evening = luna_day(rig, imported)
    a = imported(morning, datetime(2026, 6, 10, 12, 52, 36), {"timeZone": None, "description": "IMG_20260610_125236_003.jpg"})
    b = imported(evening, datetime(2026, 6, 10, 21, 4, 44), {"timeZone": None})
    fix.run_once()
    got = updates(rig)
    assert got[a]["dateTimeOriginal"] == "2026-06-10T12:52:36-05:00"  # 17:52:36 UTC, not 12:52:36 UTC
    assert got[b]["dateTimeOriginal"] == "2026-06-10T21:04:44-08:00"
    assert description_of(rig, a) == (f"IMG_20260610_125236_003.jpg\n{NOTE}2026-06-10 12:52:36 (no time zone) "
                                      "to 2026-06-10 12:52:36 (UTC-05:00)")
    assert {(TAG, a), (TAG, b)} <= set(rig.stub.tagged)
    why = fix._db.execute("SELECT why FROM changes WHERE asset_id=? AND field='dateTimeOriginal'", (a,)).fetchone()[0]
    assert "UTC-05:00" in why and "videos prove" in why
    assert a in fix._guessed()  # worked out, so never evidence for another picture


def test_a_copied_file_or_a_video_that_disagrees_proves_nothing(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    morning, evening = luna_day(rig, imported)
    written_at(morning, datetime(2026, 6, 20, 9, 0, 0))  # copied later: its modified time says nothing
    written_at(evening, datetime(2026, 6, 11, 2, 4, 48))  # would mean UTC-5, but the videos around it prove UTC-8
    a = imported(morning, datetime(2026, 6, 10, 12, 52, 36), {"timeZone": None})
    b = imported(evening, datetime(2026, 6, 10, 21, 4, 44), {"timeZone": None})
    fix.run_once()
    assert a not in updates(rig) and b not in updates(rig)
    assert {r["reason"] for r in fix.describe()["review"] if r["asset"] in (a, b)} == {NO_ZONE}


def test_a_video_of_another_camera_does_not_vouch(rig, auto):  # noqa: F811
    fix, imported, seed, _ = auto
    # only a 360 camera's clip (lens field in its name) is near: not the same camera, so its zone proves nothing
    imported(rig.add("Party/VID_20260610_125000_00_001.insv", {"CreateDate": "2026:06:10 17:50:00"}), datetime(2026, 6, 10, 17, 50))
    photo = written_at(rig.add("Party/IMG_20260610_125236_003.jpg", {"DateTimeOriginal": "2026:06:10 12:52:36", "Model": "Insta360 Luna Ultra"}),
                       datetime(2026, 6, 10, 17, 52, 40))
    a = imported(photo, datetime(2026, 6, 10, 12, 52, 36), {"timeZone": None})
    fix.run_once()
    assert a not in updates(rig)
