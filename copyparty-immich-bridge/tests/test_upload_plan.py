"""The upload plan: Python ports of the app's grouping, folder naming and camera reading, tested with the SAME cases
as the app's Dart tests (mobile/test/services/copyparty_file_pairer_test.dart, copyparty_auto_folder_test.dart).
Every value is synthetic: no real serial numbers, places or paths."""

from __future__ import annotations

import base64
import shutil
import struct
import subprocess

import pytest

from bridge.upload_plan import (CameraInfo, FileRanges, Group, NeedRange, PlanError, PlanFile, Planner, Ranges, SetFacts,
                                build_plan, day_from_filename, is_photo, normalise, pair_files, parse_exif,
                                place_for_folder, place_names_from, places_on_day_from, plan_folders, read_camera_info,
                                read_set, sanitize_folder_name, short_camera_name, xmp_sidecar_for)

MAGIC = b"8db42d694ccc418790edff439fe026bf"


# ------------------------------------------------------------------------------------------------ fixtures ---------


def insta360_trailer(model: str, serial: str, with_directory: bool = False) -> bytes:
    """The app test's insta360Trailer: records [data][u16 id][u32 len], the last record's footer in the tail."""
    info = b""
    for tag, v in ((0x0A, serial), (0x12, model), (0x1A, "v0.0.1_build1")):
        b = v.encode()
        info += bytes([tag, len(b)]) + b
    gyro = bytes(5000)
    out = bytearray()

    def record(rid, data, last=False):
        out.extend(data)
        if not last:
            out.extend(struct.pack("<HI", rid, len(data)))

    record(0x101, info)
    gyro_offset = len(out)
    last_id = 0 if with_directory else 0x300
    if with_directory:
        record(0x300, gyro)
        last_data = struct.pack("<HII", 0x101, len(info), 0) + struct.pack("<HII", 0x300, len(gyro), gyro_offset)
    else:
        last_data = gyro
    record(last_id, last_data, last=True)
    tail = bytearray(78)
    struct.pack_into("<HI", tail, 0, last_id, len(last_data))
    struct.pack_into("<I", tail, 38, len(out) + 78)
    tail[46:78] = MAGIC
    return bytes(out + tail)


def jpeg_with_exif(make="Arashi Vision", model="Insta360 X4", lat=None, lon=None) -> bytes:
    """The app test's jpegWithExif: APP1 EXIF with Make, Model, DateTimeOriginal and GPS (little-endian TIFF)."""
    ifd = lambda n: 2 + n * 12 + 4  # noqa: E731
    ifd0_at = 8
    exif_at = ifd0_at + ifd(4)
    gps_at = exif_at + ifd(1)
    data_at = gps_at + ifd(4)
    data = bytearray()

    def add(b):
        at = data_at + len(data)
        data.extend(b)
        return at

    def dms(value):
        v = abs(value)
        d = int(v)
        m = int((v - d) * 60)
        s = round((v - d - m / 60) * 3600 * 1000)
        return struct.pack("<6I", d, 1, m, 1, s, 1000)

    def entry(tag, typ, count, value):
        return struct.pack("<HHII", tag, typ, count, value)

    make_b, model_b, date_b = make.encode() + b"\0", model.encode() + b"\0", b"2026:05:02 14:30:12\0"
    make_at, model_at, date_at = add(make_b), add(model_b), add(date_b)
    lat_at, lon_at = add(dms(lat or 0)), add(dms(lon or 0))

    def ref(tag, r):
        e = bytearray(entry(tag, 2, 2, 0))
        e[8] = ord(r)
        return bytes(e)

    t = b"II" + struct.pack("<HI", 42, ifd0_at)
    t += struct.pack("<H", 4) + entry(0x010F, 2, len(make_b), make_at) + entry(0x0110, 2, len(model_b), model_at)
    t += entry(0x8769, 4, 1, exif_at) + entry(0x8825, 4, 1, gps_at) + struct.pack("<I", 0)
    t += struct.pack("<H", 1) + entry(0x9003, 2, len(date_b), date_at) + struct.pack("<I", 0)
    t += struct.pack("<H", 4) + ref(1, "S" if (lat or 0) < 0 else "N") + entry(2, 5, 3, lat_at)
    t += ref(3, "W" if (lon or 0) < 0 else "E") + entry(4, 5, 3, lon_at) + struct.pack("<I", 0) + bytes(data)
    app1 = 2 + 6 + len(t)
    return bytes([0xFF, 0xD8, 0xFF, 0xE0, 0, 4, 0, 0, 0xFF, 0xE1, app1 >> 8, app1 & 0xFF]) + b"Exif\0\0" + t + \
        bytes([0xFF, 0xDA, 0, 2, 1, 2, 3, 0xFF, 0xD9])


def f(name, d="sd/DCIM/360 18th oct", size=1000, fid=None, mtime=0, mday="2026-05-03"):
    return PlanFile(id=fid or f"{d}/{name}", path=f"{d}/{name}", name=name, size=size, mtime_ms=mtime, mday=mday)


def names(g: Group):
    return sorted(x.name for x in g.files)


def whole(data: bytes) -> Ranges:
    r = Ranges(len(data))
    r.add(0, data)
    return r


# ------------------------------------------------------------------------------------------------ pairer ----------


def test_insta360_lrv_and_insv_of_one_capture_form_one_set():
    sets = pair_files([f("VID_20261018_072236_00_004.insv"), f("LRV_20261018_072236_01_004.lrv")])
    assert len(sets) == 1 and names(sets[0]) == ["LRV_20261018_072236_01_004.lrv", "VID_20261018_072236_00_004.insv"]


def test_both_lenses_and_the_preview_land_in_one_set():
    sets = pair_files([f("VID_20261018_072236_00_004.insv"), f("VID_20261018_072236_10_004.insv"),
                       f("LRV_20261018_072236_01_004.lrv")])
    assert len(sets) == 1 and len(sets[0].files) == 3


def test_different_sequence_numbers_and_times_stay_separate():
    assert [len(s.files) for s in pair_files([f("VID_20261018_072236_00_003.insv"), f("LRV_20261018_072236_01_003.lrv"),
                                              f("VID_20261018_072236_00_004.insv"), f("LRV_20261018_072236_01_004.lrv")])] == [2, 2]
    assert len(pair_files([f("VID_20261018_072236_00_004.insv"), f("LRV_20261018_072236_01_004.lrv"),
                           f("VID_20261018_091500_00_004.insv"), f("LRV_20261018_091500_01_004.lrv")])) == 2


def test_insp_pairs_with_other_lens_and_folders_never_merge():
    assert len(pair_files([f("IMG_20261018_072236_00_001.insp"), f("IMG_20261018_072236_10_001.insp")])[0].files) == 2
    assert len(pair_files([f("VID_20261018_072236_00_004.insv", d="sd/a"), f("LRV_20261018_072236_01_004.lrv", d="sd/b")])) == 2


def test_dji_gopro_lrv_vid_pairs_by_stem():
    sets = pair_files([f("LRV_0001.lrv"), f("VID_0001.mp4")])
    assert len(sets) == 1 and len(sets[0].files) == 2


def test_xmp_sidecars_join_and_match_their_photo():
    sets = pair_files([f("DSC_0042.JPG"), f("DSC_0042.NEF"), f("DSC_0042.NEF.xmp"), f("P1010001.ORF"), f("P1010001.xmp")])
    assert len(sets) == 2
    nikon = next(s for s in sets if any(x.name == "DSC_0042.NEF" for x in s.files))
    named = {x.name: x for x in nikon.files}
    assert len(nikon.files) == 3
    assert xmp_sidecar_for(nikon.files, named["DSC_0042.NEF"]).name == "DSC_0042.NEF.xmp"
    assert xmp_sidecar_for(nikon.files, named["DSC_0042.JPG"]) is None
    oly = next(s for s in sets if any(x.name == "P1010001.ORF" for x in s.files))
    assert xmp_sidecar_for(oly.files, next(x for x in oly.files if x.name == "P1010001.ORF")).name == "P1010001.xmp"


def test_hidden_and_lone_side_files_are_skipped():
    assert pair_files([f("._DSC_0042.JPG"), f("x.jpg", d="sd/.thumbnails")]) == []
    assert pair_files([f("DJI_0001.SRT")]) == []


def test_other_cameras_are_picked_up_without_being_trigger_types():
    sets = pair_files([f("DJI_20261025123456_0001_D.MP4"), f("DJI_20261025123456_0001_D.SRT"), f("DJI_20261025123456_0001_D.LRF"),
                       f("DSC_0042.JPG"), f("DSC_0042.NEF"), f("P1010001.ORF"), f("VID_20261018_072236_00_004.mp4")])
    groups = {" + ".join(names(s)) for s in sets}
    assert groups == {"DJI_20261025123456_0001_D.LRF + DJI_20261025123456_0001_D.MP4 + DJI_20261025123456_0001_D.SRT",
                      "DSC_0042.JPG + DSC_0042.NEF", "P1010001.ORF", "VID_20261018_072236_00_004.mp4"}


def test_normalise():
    assert normalise("LRV_0001.lrv") == "0001" and normalise("IMG_1234.JPG") == "img_1234"
    assert normalise("VID_20261018_072236_00_004.insv") == "20261018_072236_004"
    assert normalise("LRV_20261018_072236_01_004.lrv") == "20261018_072236_004"


def test_camera_originals_immich_does_not_take():
    sets = pair_files([f("CAM_20261127021113_0001_D.OSV", d="sd/DCIM/CAM_001"), f("CAM_20261127021113_0001_D.LRF", d="sd/DCIM/CAM_001")])
    assert len(sets) == 1 and names(sets[0]) == ["CAM_20261127021113_0001_D.LRF", "CAM_20261127021113_0001_D.OSV"]
    assert [x.name for x in pair_files([f("GS010123.360", d="sd/DCIM/100GOPRO")])[0].files] == ["GS010123.360"]
    assert pair_files([f("CAM_20261127021113_0002_D.LRF")]) == []


# ------------------------------------------------------------------------------------------------ camera info -----


def test_video_with_insta360_trailer_gives_model_serial_and_name_day():
    data = bytes([7]) * 10000 + insta360_trailer("Insta360 X4", "TESTSERIAL0001")
    info = read_camera_info("VID_20260502_143012_00_057.mp4", whole(data))
    assert (info.model, info.serial, info.day) == ("Insta360 X4", "TESTSERIAL0001", "2026-05-02")


def test_info_record_found_through_the_directory_record():
    data = bytes([1]) * 100 + insta360_trailer("GO Ultra", "TESTSERIAL0002", with_directory=True)
    assert read_camera_info("VID_20260502_143012_00_058.insv", whole(data)).model == "GO Ultra"


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")
@pytest.mark.parametrize("with_dir", [False, True])
def test_exiftool_reads_the_same_model_from_the_synthetic_trailer(tmp_path, with_dir):
    data = (b"\0\0\0\x14ftypisom\0\0\x02\0isom" + b"\0\0\0\x48mdat" + bytes(64)
            + insta360_trailer("Insta360 X4", "TESTSERIAL0003", with_directory=with_dir))
    p = tmp_path / "VID_20260502_143012_00_090.insv"
    p.write_bytes(data)
    out = subprocess.run(["exiftool", "-ee", "-s3", "-Model", "-SerialNumber", str(p)], capture_output=True, text=True).stdout
    assert out.strip().split("\n") == ["Insta360 X4", "TESTSERIAL0003"]
    assert read_camera_info(p.name, FileRanges(str(p))).model == "Insta360 X4"


def test_cut_short_file_has_no_model_and_does_not_throw():
    info = read_camera_info("VID_20260502_143012_00_001.insv", whole(bytes([3]) * 467))
    assert info.model is None and info.day == "2026-05-02"


def test_photo_gives_model_day_and_gps():
    info = read_camera_info("IMG_0001.jpg", whole(jpeg_with_exif(lat=-33.5, lon=-70.25)))
    assert info.model == "Insta360 X4" and info.day == "2026-05-02"
    assert abs(info.lat + 33.5) < 1e-4 and abs(info.lon + 70.25) < 1e-4


def test_raw_orf_and_nef_read_like_tiff():
    jpeg = jpeg_with_exif(make="OLYMPUS CORPORATION", model="E-M1MarkIII")
    tiff_at = jpeg.index(b"II*")
    orf = bytearray(jpeg[tiff_at:])
    orf[2], orf[3] = 0x52, 0x4F
    assert parse_exif(bytes(orf)).model == "E-M1MarkIII"
    assert parse_exif(jpeg[tiff_at:]).make == "OLYMPUS CORPORATION"
    assert is_photo("P1010001.ORF") and is_photo("DSC_0042.NEF")


def test_day_from_names():
    assert day_from_filename("DJI_20261025123456_0001_D.MP4") == "2026-10-25"
    assert day_from_filename("DJI_0001.JPG") is None
    assert day_from_filename("CAM_20261127021113_0001_D.OSV") == "2026-11-27"


def test_gps_zero_zero_is_no_gps_and_garbage_never_throws():
    assert not parse_exif(jpeg_with_exif(lat=0, lon=0)).has_gps
    assert parse_exif(bytes([0xFF, 0xD8, 0xFF, 0xE1, 0xFF, 0xFF])).model is None
    assert parse_exif(b"").model is None


# ------------------------------------------------------------------------------------------------ folder names ----


def test_camera_names_are_shortened():
    cases = [(("Insta360 X4", None), "X4"), (("Insta360 GO Ultra", None), "GO Ultra"),
             (("Insta360 Luna Ultra", None), "Luna Ultra"), (("Luna Ultra", None), "Luna Ultra"),
             (("HERO9 Black", None), "HERO9 Black"), (("GoPro HERO12 Black", None), "HERO12 Black"), ((None, None), None),
             (("NIKON Z 6_2", "NIKON CORPORATION"), "Nikon Z 6_2"), (("NIKON D7500", "NIKON CORPORATION"), "Nikon D7500"),
             (("E-M1MarkIII", "OLYMPUS CORPORATION"), "Olympus E-M1MarkIII"),
             (("E-M5MarkII", "OLYMPUS IMAGING CORP."), "Olympus E-M5MarkII"),
             (("OM-1", "OM Digital Solutions"), "OM System OM-1"), (("FC3582", "DJI"), "DJI Mini 3 Pro"),
             (("FC9999", "DJI"), "DJI FC9999"), (("Canon EOS R5", "Canon"), "Canon EOS R5"),
             (("X4", "Arashi Vision"), "X4"), (("HERO9 Black", "GoPro"), "HERO9 Black")]
    for (model, make), want in cases:
        assert short_camera_name(model, make) == want, (model, make)


def test_place_names_lose_accents_and_unsafe_characters():
    assert place_for_folder("Málaga") == "Malaga" and place_for_folder("São Paulo") == "Sao Paulo"
    assert place_for_folder("A/B: C") == "A B C" and sanitize_folder_name("..hidden") == "hidden"


def test_place_date_camera_one_folder_per_day_and_camera():
    facts = [SetFacts("a", "2026-05-02", CameraInfo(model="Insta360 X4")),
             SetFacts("b", "2026-05-02", CameraInfo(model="Insta360 GO Ultra")),
             SetFacts("c", "2026-05-03", CameraInfo(model="Insta360 X4"))]
    assert plan_folders(facts, {"2026-05-02": "Lisbon", "2026-05-03": None}) == {
        "a": "Lisbon 2026-05-02 X4", "b": "Lisbon 2026-05-02 GO Ultra", "c": "2026-05-03 X4"}


def test_no_model_takes_the_most_common_camera_else_camera():
    assert plan_folders([SetFacts("a", "2026-05-02", CameraInfo(model="Insta360 X4")),
                         SetFacts("b", "2026-05-02", CameraInfo())], {})["b"] == "2026-05-02 X4"
    assert plan_folders([SetFacts("x", "2026-05-02", CameraInfo())], {})["x"] == "2026-05-02 Camera"


def test_serials_split_two_cameras_of_one_model_but_never_a_fake_serial():
    p = plan_folders([SetFacts("a", "2026-05-02", CameraInfo(model="Insta360 X4", serial="TESTAAAA1111")),
                      SetFacts("b", "2026-05-02", CameraInfo(model="Insta360 X4", serial="TESTBBBB2222"))], {})
    assert set(p.values()) == {"2026-05-02 X4 1111", "2026-05-02 X4 2222"}
    p = plan_folders([SetFacts("a", "2026-05-02", CameraInfo(model="Insta360 X4", serial="TESTAAAA1111")),
                      SetFacts("b", "2026-05-02", CameraInfo(model="Insta360 X4", serial="v1.0.44")),
                      SetFacts("c", "2026-05-02", CameraInfo(model="Insta360 X4"))], {})
    assert set(p.values()) == {"2026-05-02 X4"}


def test_rename_sanitising():
    assert sanitize_folder_name("Reef dive/2") == "Reef dive 2"


# ------------------------------------------------------------------------------------------------ planning --------


def facts_plan(groups_infos, today="2026-05-03", places_on_day=None, place_names=None):
    groups = [Group(id=gid, dir="card", files=[f(n, d="card") for n in files]) for gid, files, _ in groups_infos]
    infos = {gid: info for gid, _f, info in groups_infos}
    return build_plan(groups, infos, today, places_on_day, place_names)


def by_id(plan):
    return {g["id"]: g for g in plan["groups"]}


def test_gps_in_a_photo_names_the_place_with_alternatives_and_no_phone_location():
    """The app's 'GPS in a photo wins' case. The bridge has no phone location (D3), so the GPS-less recent day
    takes its place only from the person's Immich photos that day, or none."""
    lookups = []

    def place_names(lat, lon):
        lookups.append(f"{float(lat)},{float(lon)}")
        return ["Málaga", "malaga", "Test County"] if lat == 10 else ["Testville"]

    plan = by_id(facts_plan([
        ("s1", ["IMG_20260502_100000_00_001.insp"], CameraInfo(model="Insta360 X4", day="2026-05-02", lat=10, lon=20)),
        ("s2", ["VID_20260503_100000_00_002.insv"], CameraInfo(model="Insta360 X4", day="2026-05-03")),
        ("s3", ["VID_20260410_100000_00_003.insv"], CameraInfo(model="Insta360 X4", day="2026-04-10")),
    ], place_names=place_names))
    assert {k: v["folder"] for k, v in plan.items()} == {"s1": "Malaga 2026-05-02 X4", "s2": "2026-05-03 X4", "s3": "2026-04-10 X4"}
    assert lookups == ["10.0,20.0"]
    assert plan["s1"]["alternatives"] == ["Test County 2026-05-02 X4", "2026-05-02 X4"]
    assert plan["s1"]["destination"] == {"path": "Malaga 2026-05-02 X4"} and plan["s3"]["alternatives"] == []


def test_a_day_without_gps_takes_the_places_of_the_persons_immich_photos_that_day():
    asked = []

    def places_on_day(day):
        asked.append(day)
        return ["Testtown", "Test State"] if day == "2026-10-25" else []

    plan = by_id(facts_plan([
        ("a", ["VID_20261025_100000_00_001.insv"], CameraInfo(model="Insta360 Luna Ultra", day="2026-10-25")),
        ("b", ["VID_20261026_100000_00_002.insv"], CameraInfo(model="Insta360 Luna Ultra", day="2026-10-26")),
    ], today="2026-11-26", places_on_day=places_on_day))
    assert plan["a"]["folder"] == "Testtown 2026-10-25 Luna Ultra" and plan["b"]["folder"] == "2026-10-26 Luna Ultra"
    assert plan["a"]["alternatives"] == ["Test State 2026-10-25 Luna Ultra", "2026-10-25 Luna Ultra"]
    assert set(asked) == {"2026-10-25", "2026-10-26"} and plan["a"]["place_source"] == "your Immich photos that day"


def test_a_failing_place_lookup_leaves_the_place_out():
    def boom(*a):
        raise OSError("offline")

    plan = by_id(facts_plan([("s", ["VID_20260503_100000_00_002.insv"], CameraInfo(model="Insta360 X4", day="2026-05-03"))],
                            places_on_day=boom, place_names=boom))
    assert plan["s"]["folder"] == "2026-05-03 X4"


def test_without_a_date_the_modification_day_is_used():
    g = Group(id="s", dir="card", files=[f("GX010123.MP4", d="card", size=10, mday="2026-05-03")])
    info = read_set(g, {g.files[0].id: whole(bytes(10))})
    assert info.day == "2026-05-03"
    assert by_id(build_plan([g], {"s": info}, "2026-06-01", None, None))["s"]["folder"] == "2026-05-03 Camera"


# ------------------------------------------------------------------------------------------------ range rounds ----


def run_rounds(planner, files: dict[str, bytes], meta=None, **kw):
    """Drives POST /api/upload/plan the way the page does: answers each `need` from the real bytes."""
    body = {"files": [{"id": n, "path": f"card/{n}", "size": len(b), "mtime": 0, "mday": "2026-05-03"} for n, b in files.items()],
            "today": "2026-05-03"}
    sent = 0
    for _ in range(80):
        ans = planner.round("alice", body, ["lrv", "insv", "insp"], kw.get("places_on_day"), kw.get("place_names"))
        if "need" not in ans:
            return ans, sent
        ranges = []
        for n in ans["need"]:
            data = files[n["id"]][n["pos"]:n["pos"] + n["len"]]
            sent += len(data)
            ranges.append({"id": n["id"], "pos": n["pos"], "data": base64.b64encode(data).decode()})
        body = {"plan_id": ans["plan_id"], "ranges": ranges}
    raise AssertionError("too many rounds")


def test_rounds_read_only_small_ranges_never_the_gyro_or_video():
    big_video = bytes([7]) * 3_000_000 + insta360_trailer("Insta360 X4", "TESTSERIAL0001")
    photo = jpeg_with_exif(lat=10, lon=20) + bytes(900_000)
    files = {"VID_20260502_143012_00_057.insv": big_video, "LRV_20260502_143012_01_057.lrv": bytes(500_000),
             "IMG_20260502_150000_00_001.insp": photo}
    plan, sent = run_rounds(Planner(), files, place_names=lambda lat, lon: ["Testville"])
    folders = {g["folder"] for g in plan["groups"]}
    assert folders == {"Testville 2026-05-02 X4"}
    assert sent < 256 * 1024 + 3 * 4096 + 5000  # the photo header + a few trailer pieces, not MBs
    assert plan["v"] == 1 and all(set(g) >= {"files", "destination", "folder", "alternatives"} for g in plan["groups"])


def test_rounds_handle_the_directory_trailer_and_files_without_one():
    files = {"VID_20260502_143012_00_058.insv": bytes(100) + insta360_trailer("GO Ultra", "TESTSERIAL0002", True),
             "GX010123.MP4": bytes(200), "notes.txt": b"x"}
    plan, _ = run_rounds(Planner(), files)
    got = {g["files"][0]["name"]: g["folder"] for g in plan["groups"]}
    assert got == {"VID_20260502_143012_00_058.insv": "2026-05-02 GO Ultra", "GX010123.MP4": "2026-05-03 GO Ultra"}
    assert plan["grouped"] == 2


def test_plan_requests_are_checked():
    p = Planner()
    for body in [{}, {"files": []}, {"files": [{"id": "a", "path": "/abs", "size": 1, "mtime": 0}]},
                 {"files": [{"id": "a", "path": "x/../y.jpg", "size": 1, "mtime": 0}]},
                 {"files": [{"id": "a", "path": "y.jpg", "size": -1, "mtime": 0}]},
                 {"files": [{"id": "a", "path": "y.jpg", "size": 1, "mtime": 0}, {"id": "a", "path": "z.jpg", "size": 1, "mtime": 0}]},
                 {"plan_id": "nope"}]:
        with pytest.raises(PlanError):
            p.round("alice", body, [], None, None)
    ans = p.round("alice", {"files": [{"id": "a", "path": "y.jpg", "size": 1000, "mtime": 0}]}, [], None, None)
    with pytest.raises(PlanError):  # another person cannot continue alice's plan
        p.round("bob", {"plan_id": ans["plan_id"]}, [], None, None)


def test_ranges_raise_for_missing_bytes():
    r = Ranges(100)
    r.add(10, b"abcdef")
    assert r.read_at(11, 3) == b"bcd" and r.read_at(200, 5) == b""
    with pytest.raises(NeedRange) as ex:
        r.read_at(14, 10)
    assert (ex.value.pos, ex.value.length) == (14, 10)


# ------------------------------------------------------------------------------------------------ place lookups ---


class FakeClient:
    def __init__(self):
        self.bodies = []

    def search_metadata(self, body):
        self.bodies.append(body)
        items = [{"exifInfo": {"city": "Testtown", "state": "Test State"}}] * 3 + [{"exifInfo": {"city": "Otherville"}}]
        return {"assets": {"items": items}}


def test_places_on_day_asks_the_persons_immich_for_that_local_day():
    c = FakeClient()
    assert places_on_day_from(c, utc_offset_min=-300)("2026-10-25") == ["Testtown", "Otherville", "Test State"]
    assert c.bodies[0]["takenAfter"] == "2026-10-25T05:00:00Z" and c.bodies[0]["takenBefore"] == "2026-10-26T05:00:00Z"
    assert place_names_from(lambda lat, lon: [{"city": "Testville", "state": "Test State"}])(1, 2) == ["Testville", "Test State"]
