"""Upload plan for browser uploads: which files belong together and which folder each group goes to.

Python ports of the phone app's copyparty_file_pairer.dart (grouping), copyparty_auto_folder.dart (folder names,
`<Place> <YYYY-MM-DD> <Camera>`) and copyparty_camera_info.dart (EXIF and the Insta360 trailer), checked against
the app's own test cases (tests/test_upload_plan.py). Keep them in step with the app: when one changes, port it.

The browser never parses files. The camera reader works on a `Ranges` source: when it needs bytes it was not given,
it raises NeedRange, and the plan answers "send these ranges" (POST /api/upload/plan rounds) instead of a plan.
"""

from __future__ import annotations

import base64
import collections
import re
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Callable

PLAN_VERSION = 1

# ------------------------------------------------------------------------------------------------ pairer ----------

TRIGGER_DEFAULT = ["lrv", "insv", "insp"]
STRIP_PREFIXES = ["LRV_", "VID_", "LIV_", "PHO_", "THM_"]
INSTA360_STEM = re.compile(r"^[A-Za-z]{2,4}_(\d{8})_(\d{6})_\d{2}_(\d{3,})$")
NATIVE_IMMICH = {"jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "mp4", "mov", "avi", "mkv", "webm", "raw", "dng",
                 "arw", "cr2", "cr3", "nef", "orf", "rw2"}
CAMERA_ORIGINALS = {"osv", "360"}


def ext_of(name: str) -> str:
    dot = name.rfind(".")
    if dot < 0 or dot == len(name) - 1:
        return ""
    return name[dot + 1:].lower()


def normalise(filename: str) -> str:
    """The app's CopypartyFilePairer.normalise: the capture's stem, shared by all its files."""
    stem = filename
    dot = stem.rfind(".")
    if dot > 0:
        is_xmp = stem[dot + 1:].lower() == "xmp"
        stem = stem[:dot]
        inner = stem.rfind(".")
        if is_xmp and inner > 0:
            stem = stem[:inner]
    m = INSTA360_STEM.match(stem)
    if m:
        return f"{m.group(1)}_{m.group(2)}_{m.group(3)}"
    upper = stem.upper()
    for prefix in STRIP_PREFIXES:
        if upper.startswith(prefix):
            stem = stem[len(prefix):]
            break
    return stem.lower()


def is_native_immich(name: str) -> bool:
    return ext_of(name) in NATIVE_IMMICH


@dataclass
class PlanFile:
    id: str
    path: str  # relative path as picked ("Card/DCIM/VID_….insv"), "/" separated
    name: str
    size: int
    mtime_ms: int
    mday: str = ""  # the browser's local day of mtime, YYYY-MM-DD


@dataclass
class Group:
    id: str
    dir: str
    files: list[PlanFile]
    triggers: set[str] = field(default_factory=set)


def pair_files(files: list[PlanFile], trigger_extensions: list[str] | None = None) -> list[Group]:
    """The app's pairFiles: per folder, groups started by a trigger file, an Immich photo/video/RAW or a camera
    original; same-stem side files join; a side file alone and anything hidden are skipped."""
    triggers = [e.lower() for e in (TRIGGER_DEFAULT if trigger_extensions is None else trigger_extensions)]
    by_dir: dict[str, list[PlanFile]] = {}
    for f in files:
        if any(p.startswith(".") and p not in (".", "..") for p in f.path.split("/")):
            continue
        d = f.path[: f.path.rfind("/")] if "/" in f.path else ""
        by_dir.setdefault(d, []).append(f)
    out: list[Group] = []
    for d, in_dir in by_dir.items():
        stems: dict[str, list[PlanFile]] = {}
        for f in in_dir:
            stems.setdefault(normalise(f.name), []).append(f)
        for stem, group in stems.items():
            if not any(ext_of(f.name) in triggers or is_native_immich(f.name) or ext_of(f.name) in CAMERA_ORIGINALS
                       for f in group):
                continue
            trig = {f.id for f in group if ext_of(f.name) in triggers}
            ordered = sorted(group, key=lambda f: (f.id not in trig, f.name))
            out.append(Group(id=f"{d}/{stem}", dir=d, files=ordered, triggers=trig))
    return out


def xmp_sidecar_for(files: list[PlanFile], media: PlanFile) -> PlanFile | None:
    whole = f"{media.name}.xmp".lower()
    dot = media.name.rfind(".")
    base = f"{media.name[:dot] if dot > 0 else media.name}.xmp".lower()
    by_base = None
    for f in files:
        if f is media:
            continue
        n = f.name.lower()
        if n == whole:
            return f
        if n == base:
            by_base = f
    return by_base


# ------------------------------------------------------------------------------------------------ folder names ----

BRANDS = {"nikon": "Nikon", "olympus": "Olympus", "om digital solutions": "OM System", "om system": "OM System",
          "dji": "DJI", "canon": "Canon", "sony": "Sony", "fujifilm": "Fujifilm", "panasonic": "Panasonic",
          "samsung": "Samsung", "apple": "Apple", "google": "Google", "leica": "Leica", "ricoh": "Ricoh",
          "pentax": "Pentax", "hasselblad": "Hasselblad"}
DJI_CODES = {"FC220": "Mavic Pro", "FC6310": "Phantom 4 Pro", "FC2103": "Mavic Air", "FC7203": "Mavic Mini",
             "FC7303": "Mini 2", "FC3170": "Mavic Air 2", "FC3411": "Air 2S", "FC3582": "Mini 3 Pro", "FC3682": "Mini 3",
             "FC8482": "Mini 4 Pro", "L1D-20C": "Mavic 2 Pro", "FC2204": "Mavic 2 Zoom"}
FOLD = {"à": "a", "á": "a", "â": "a", "ã": "a", "ä": "a", "å": "a", "ā": "a", "ç": "c", "č": "c", "è": "e", "é": "e",
        "ê": "e", "ë": "e", "ē": "e", "ì": "i", "í": "i", "î": "i", "ï": "i", "ī": "i", "ñ": "n", "ń": "n", "ò": "o",
        "ó": "o", "ô": "o", "õ": "o", "ö": "o", "ø": "o", "ō": "o", "ù": "u", "ú": "u", "û": "u", "ü": "u", "ū": "u",
        "ý": "y", "ÿ": "y", "š": "s", "ś": "s", "ž": "z", "ź": "z", "ż": "z", "ł": "l", "ß": "ss"}
MAX_PLACE_OPTIONS = 4


def sanitize_folder_name(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1F]', " ", name)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^\.+", "", s).strip()
    if len(s) > 100:
        s = s[:100].strip()
    return s


def place_for_folder(place: str) -> str:
    out = []
    for ch in place:
        lower = ch.lower()
        f = FOLD.get(lower)
        if f is None:
            out.append(ch)
        else:
            out.append(f if ch == lower else f[:1].upper() + f[1:])
    return sanitize_folder_name("".join(out))


def _brand_of(make: str | None) -> str | None:
    raw = (make or "").strip()
    if not raw:
        return None
    norm = raw.lower()
    norm = re.sub(r"[,.]", " ", norm)
    norm = re.sub(r"\b(corporation|corp|imaging|co|ltd|inc|company)\b", "", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    for k, v in BRANDS.items():
        if norm == k or norm.startswith(k + " "):
            return v
    word = raw.split()[0]
    return word[0] + word[1:].lower() if word == word.upper() and len(word) > 3 else word


def short_camera_name(model: str | None, make: str | None = None) -> str | None:
    if model is None:
        return None
    m = re.sub(r"\s+", " ", model).strip()
    maker_prefix = re.compile(r"^(insta360|arashi vision|gopro)\s+", re.I)
    insta_or_gopro = bool(maker_prefix.search(m)) or bool(re.match(r"^(insta360|arashi|gopro)", (make or "").strip(), re.I))
    brand = None if insta_or_gopro else _brand_of(make)
    if brand is None:
        m = sanitize_folder_name(maker_prefix.sub("", m, count=1).strip())
        return m or None
    m = re.sub("^" + re.escape(brand) + r"\s+", "", m, count=1, flags=re.I)
    make_word = make.strip().split()[0]
    m = re.sub("^" + re.escape(make_word) + r"\s+", "", m, count=1, flags=re.I).strip()
    if brand == "DJI":
        m = DJI_CODES.get(m.upper(), m)
    out = sanitize_folder_name(brand if not m else f"{brand} {m}")
    return out or None


def _valid_serial(serial: str | None) -> str | None:
    v = (serial or "").strip()
    return v if re.fullmatch(r"[A-Za-z0-9]{6,}", v) else None


@dataclass
class CameraInfo:
    make: str | None = None
    model: str | None = None
    serial: str | None = None
    day: str | None = None
    lat: float | None = None
    lon: float | None = None

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None

    def merge(self, other: "CameraInfo") -> "CameraInfo":
        return CameraInfo(make=self.make if self.make is not None else other.make,
                          model=self.model if self.model is not None else other.model,
                          serial=self.serial if self.serial is not None else other.serial,
                          day=self.day if self.day is not None else other.day,
                          lat=self.lat if self.has_gps else other.lat,
                          lon=self.lon if self.has_gps else other.lon)


@dataclass
class SetFacts:
    set_id: str
    day: str
    info: CameraInfo


def plan_folders(sets: list[SetFacts], place_by_day: dict[str, str | None]) -> dict[str, str]:
    """The app's planFolders: set id -> `<Place> <YYYY-MM-DD> <Camera>`."""
    label = {s.set_id: short_camera_name(s.info.model, s.info.make) for s in sets}
    counts: dict[str, int] = {}
    for l in label.values():
        if l is not None:
            counts[l] = counts.get(l, 0) + 1
    common = None
    for k, v in counts.items():
        if common is None or v > counts[common]:
            common = k
    serials: dict[str, set[str]] = {}
    for s in sets:
        l, serial = label[s.set_id], _valid_serial(s.info.serial)
        if l is not None and serial is not None:
            serials.setdefault(l, set()).add(serial)
    out: dict[str, str] = {}
    for s in sets:
        camera = label[s.set_id] or common or "Camera"
        serial = _valid_serial(s.info.serial)
        if label[s.set_id] is not None and len(serials.get(camera, ())) > 1 and serial is not None:
            camera = f"{camera} {serial if len(serial) <= 4 else serial[-4:]}"
        place = place_by_day.get(s.day)
        parts = ([place] if place else []) + [s.day, camera]
        out[s.set_id] = sanitize_folder_name(" ".join(parts))
    return out


def clean_places(names) -> list[str]:
    out: list[str] = []
    for n in names:
        p = place_for_folder(str(n))
        if p and not any(o.lower() == p.lower() for o in out):
            out.append(p)
    return out[:MAX_PLACE_OPTIONS]


# ------------------------------------------------------------------------------------------------ camera info -----

PHOTO_EXT = {"jpg", "jpeg", "insp", "dng", "nef", "orf", "arw", "cr2", "rw2"}
VIDEO_EXT = {"insv", "mp4", "mov", "osv", "360"}
EXIF_READ_BYTES = 256 * 1024
INSTA360_MAGIC = b"8db42d694ccc418790edff439fe026bf"


def is_photo(name: str) -> bool:
    return ext_of(name) in PHOTO_EXT


def is_video(name: str) -> bool:
    return ext_of(name) in VIDEO_EXT


class NeedRange(Exception):
    def __init__(self, pos: int, length: int):
        super().__init__(f"need {length} bytes at {pos}")
        self.pos = pos
        self.length = length


class Ranges:
    """Byte ranges of one file the browser has sent. read_at raises NeedRange for bytes it does not have."""

    def __init__(self, size: int):
        self.size = size
        self.parts: dict[int, bytes] = {}

    def add(self, pos: int, data: bytes) -> None:
        self.parts[pos] = data

    def read_at(self, pos: int, n: int) -> bytes:
        if pos < 0 or pos >= self.size or n <= 0:
            return b""
        n = min(n, self.size - pos)
        for start, data in self.parts.items():
            if start <= pos and pos + n <= start + len(data):
                return data[pos - start: pos - start + n]
        raise NeedRange(pos, n)


class FileRanges(Ranges):
    """The same reader on a file on disk (files already on copyparty)."""

    def __init__(self, path: str):
        import os

        super().__init__(os.path.getsize(path))
        self.path = path

    def read_at(self, pos: int, n: int) -> bytes:
        if pos < 0 or pos >= self.size or n <= 0:
            return b""
        with open(self.path, "rb") as fh:
            fh.seek(pos)
            return fh.read(min(n, self.size - pos))


def day_from_filename(name: str) -> str | None:
    m = re.match(r"^[A-Za-z]{2,4}_(\d{4})(\d{2})(\d{2})_\d{6}_", name) or re.match(r"^[A-Za-z]{2,4}_(\d{4})(\d{2})(\d{2})\d{6}_", name)
    if not m:
        return None
    mo, d = int(m.group(2)), int(m.group(3))
    if not 1 <= mo <= 12 or not 1 <= d <= 31:
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def read_camera_info(name: str, src: Ranges) -> CameraInfo:
    """The app's CameraInfoReader.read: name date, EXIF of a photo's first 256 KiB, the Insta360 trailer. Raises
    NeedRange when bytes are missing; never fails on bad data."""
    info = CameraInfo(day=day_from_filename(name))
    if is_photo(name):
        info = info.merge(parse_exif(src.read_at(0, EXIF_READ_BYTES)))
    if is_photo(name) or is_video(name):
        info = info.merge(read_insta360_trailer(src) or CameraInfo())
    return info


def _find_tiff(b: bytes) -> int | None:
    def raw_mark(c2, c3):
        return (c2 == 0x52 and c3 in (0x4F, 0x53)) or (c2 == 0x55 and c3 == 0)

    if len(b) >= 4 and ((b[0] == 0x49 and b[1] == 0x49 and ((b[2] == 42 and b[3] == 0) or raw_mark(b[2], b[3])))
                        or (b[0] == 0x4D and b[1] == 0x4D and ((b[2] == 0 and b[3] == 42) or (b[2] == 0x4F and b[3] == 0x52)))):
        return 0
    if len(b) < 4 or b[0] != 0xFF or b[1] != 0xD8:
        return None
    i = 2
    while i + 4 <= len(b):
        if b[i] != 0xFF:
            return None
        marker = b[i + 1]
        if marker in (0xD9, 0xDA):
            return None
        ln = (b[i + 2] << 8) | b[i + 3]
        if ln < 2:
            return None
        if marker == 0xE1 and i + 10 <= len(b) and b[i + 4:i + 10] == b"Exif\0\0":
            return i + 10
        i += 2 + ln
    return None


def parse_exif(b: bytes) -> CameraInfo:
    try:
        t = _find_tiff(b)
        return CameraInfo() if t is None else _Tiff(b, t).read()
    except Exception:  # noqa: BLE001 - a bad header is never fatal, as in the app
        return CameraInfo()


class _Tiff:
    def __init__(self, b: bytes, base: int):
        self.b, self.base = b, base
        self.e = "<" if b[base] == 0x49 else ">"

    def u16(self, o):
        return struct.unpack_from(self.e + "H", self.b, o)[0]

    def u32(self, o):
        return struct.unpack_from(self.e + "I", self.b, o)[0]

    def read(self) -> CameraInfo:
        b, base = self.b, self.base
        t0 = self.entries(base + self.u32(base + 4))
        make, model = self.ascii(t0.get(0x010F)), self.ascii(t0.get(0x0110))
        day = serial = None
        ex_ptr = t0.get(0x8769)
        if ex_ptr is not None:
            ex = self.entries(base + ex_ptr[2])
            day = _day_of(self.ascii(ex.get(0x9003)) or self.ascii(ex.get(0x9004)))
            serial = self.ascii(ex.get(0xA431))
        if day is None:
            day = _day_of(self.ascii(t0.get(0x0132)))
        lat = lon = None
        gps_ptr = t0.get(0x8825)
        if gps_ptr is not None:
            g = self.entries(base + gps_ptr[2])
            lat = self.coord(g.get(2), self.ascii(g.get(1)))
            lon = self.coord(g.get(4), self.ascii(g.get(3)))
            if lat is None or lon is None or (lat == 0 and lon == 0) or abs(lat) > 90 or abs(lon) > 180:
                lat = lon = None
        return CameraInfo(make=make, model=model, serial=serial, day=day, lat=lat, lon=lon)

    def entries(self, off: int) -> dict[int, tuple[int, int, int, int]]:
        out: dict[int, tuple[int, int, int, int]] = {}
        if off < self.base or off + 2 > len(self.b):
            return out
        n = self.u16(off)
        for i in range(min(n, 512)):
            p = off + 2 + i * 12
            if p + 12 > len(self.b):
                break
            out[self.u16(p)] = (self.u16(p + 2), self.u32(p + 4), self.u32(p + 8), p + 8)  # type, count, value, inline
        return out

    def ascii(self, x) -> str | None:
        if x is None or x[0] != 2 or x[1] == 0 or x[1] > 1024:
            return None
        start = x[3] if x[1] <= 4 else self.base + x[2]
        if start < 0 or start + x[1] > len(self.b):
            return None
        s = self.b[start:start + x[1]].decode("latin-1").replace("\0", "").strip()
        return s or None

    def coord(self, x, ref) -> float | None:
        if x is None or x[0] != 5 or x[1] != 3:
            return None
        start = self.base + x[2]
        if start + 24 > len(self.b):
            return None

        def r(i):
            d = self.u32(start + i * 8 + 4)
            return 0 if d == 0 else self.u32(start + i * 8) / d

        v = r(0) + r(1) / 60 + r(2) / 3600
        return -v if ref in ("S", "W") else v


def _day_of(exif_date: str | None) -> str | None:
    m = re.match(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})", exif_date or "")
    if not m or m.group(1) == "0000":
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def read_insta360_trailer(src: Ranges) -> CameraInfo | None:
    """The app's readInsta360Trailer (exiftool ProcessInsta360): footers walked backwards, data never read."""
    ln = src.size
    if ln < 78:
        return None
    tail = src.read_at(ln - 78, 78)
    if len(tail) != 78 or tail[46:] != INSTA360_MAGIC:
        return None
    trailer_len = struct.unpack_from("<I", tail, 38)[0]
    if trailer_len < 78 or trailer_len > ln:
        return None
    trailer_start = ln - trailer_len
    rid = struct.unpack_from("<H", tail, 0)[0]
    rec_len = struct.unpack_from("<I", tail, 2)[0]
    end = ln - 78
    for _ in range(512):
        start = end - rec_len
        if start < trailer_start:
            return None
        if rid == 0x101:
            return _parse_info_record(src.read_at(start, min(rec_len, 4096)))
        if rid == 0 and 10 <= rec_len <= 65536:
            d = src.read_at(start, rec_len)
            for p in range(0, len(d) - 9, 10):
                r_id, siz, off = struct.unpack_from("<HII", d, p)
                if r_id == 0x101 and siz > 0 and off + siz < trailer_len:
                    return _parse_info_record(src.read_at(trailer_start + off, min(siz, 4096)))
        if start - 6 < trailer_start:
            return None
        footer = src.read_at(start - 6, 6)
        if len(footer) != 6:
            return None
        rid, rec_len = struct.unpack_from("<HI", footer, 0)
        end = start - 6
    return None


def _parse_info_record(b: bytes) -> CameraInfo:
    serial = model = None
    p = 0
    for _ in range(8):
        if p + 2 > len(b):
            break
        tag, n = b[p], b[p + 1]
        if p + 2 + n > len(b):
            break
        value = b[p + 2:p + 2 + n].decode("utf-8", "replace").replace("\0", "").strip()
        if tag == 0x0A:
            serial = value
        elif tag == 0x12:
            model = value
        p += 2 + n
    return CameraInfo(make=None if model is None else "Insta360", model=model or None, serial=serial or None)


# ------------------------------------------------------------------------------------------------ the plan --------


def _candidates(group: Group) -> list[PlanFile]:
    """Files read per set, best first: photos (EXIF), then the main video; never the .lrv preview. At most 3."""
    def rank(f):
        return 0 if is_photo(f.name) else 1 if is_video(f.name) else 9

    return sorted((f for f in group.files if rank(f) < 9), key=rank)[:3]


def read_set(group: Group, ranges: dict[str, Ranges]) -> CameraInfo:
    """The app's _readSet. Raises NeedRange (with the file id set on it) when bytes are missing."""
    info = CameraInfo()
    for f in _candidates(group):
        try:
            info = info.merge(read_camera_info(f.name, ranges.setdefault(f.id, Ranges(f.size))))
        except NeedRange as nr:
            nr.file_id = f.id  # type: ignore[attr-defined]
            raise
        if info.model is not None and info.day is not None:
            break
    if info.day is None:
        for f in group.files:
            d = day_from_filename(f.name)
            if d is not None:
                return info.merge(CameraInfo(day=d))
        oldest = min(group.files, key=lambda f: f.mtime_ms, default=None)
        if oldest is not None and oldest.mday:
            info = info.merge(CameraInfo(day=oldest.mday))
    return info


PlacesOnDay = Callable[[str], list[str]]
PlaceNames = Callable[[float, float], list[str]]

MAX_FILES = 20000
MAX_RANGE = 1 << 20
ROUND_BYTES = 12 << 20
SESSION_TTL_S = 900


@dataclass
class PlanSession:
    id: str
    uid: str
    files: list[PlanFile]
    groups: list[Group]
    today: str
    ranges: dict[str, Ranges] = field(default_factory=dict)
    at: float = 0.0
    rounds: int = 0


class PlanError(ValueError):
    pass


class Planner:
    """Round-based planning sessions, per person, kept 15 minutes."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, PlanSession] = {}

    def _clean_files(self, raw: Any) -> list[PlanFile]:
        if not isinstance(raw, list) or not raw:
            raise PlanError("send the files to plan")
        if len(raw) > MAX_FILES:
            raise PlanError(f"at most {MAX_FILES} files in one plan")
        out, seen = [], set()
        for f in raw:
            if not isinstance(f, dict):
                raise PlanError("each file must be an object")
            fid, path, size, mtime = f.get("id"), f.get("path"), f.get("size"), f.get("mtime")
            mday = f.get("mday") or ""
            if not isinstance(fid, str) or not fid or len(fid) > 64 or fid in seen:
                raise PlanError("each file needs its own short id")
            if not isinstance(path, str) or not path or len(path) > 4096 or "\\" in path or path.startswith("/"):
                raise PlanError("file path must be the relative path as picked")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise PlanError("file size must be bytes")
            if not isinstance(mtime, int) or isinstance(mtime, bool):
                raise PlanError("mtime must be milliseconds")
            if not isinstance(mday, str) or (mday and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", mday)):
                raise PlanError("mday must be YYYY-MM-DD")
            seen.add(fid)
            parts = [p for p in path.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts) or not parts:
                raise PlanError("file path may not contain '..'")
            out.append(PlanFile(id=fid, path="/".join(parts), name=parts[-1], size=size, mtime_ms=mtime, mday=mday))
        return out

    def round(self, uid: str, body: Any, trigger_extensions: list[str], places_on_day: PlacesOnDay | None,
              place_names: PlaceNames | None) -> dict:
        """One POST /api/upload/plan: start (files) or continue (plan_id + ranges). Answers `need` or the plan."""
        if not isinstance(body, dict):
            raise PlanError("send a JSON object")
        now = self.clock()
        with self._lock:
            for k in [k for k, s in self._sessions.items() if now - s.at > SESSION_TTL_S]:
                del self._sessions[k]
        pid = body.get("plan_id")
        if pid is None:
            files = self._clean_files(body.get("files"))
            today = body.get("today") or date.today().isoformat()
            if not isinstance(today, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", today):
                raise PlanError("today must be YYYY-MM-DD")
            sess = PlanSession(id=uuid.uuid4().hex, uid=uid, files=files, groups=pair_files(files, trigger_extensions),
                               today=today)
            with self._lock:
                self._sessions[sess.id] = sess
        else:
            with self._lock:
                sess = self._sessions.get(pid) if isinstance(pid, str) else None
            if sess is None or sess.uid != uid:
                raise PlanError("that plan has expired; start again")
        sess.at = now
        sess.rounds += 1
        if sess.rounds > 60:
            raise PlanError("the plan needed too many rounds")
        by_id = {f.id: f for f in sess.files}
        for r in body.get("ranges") or []:
            if not isinstance(r, dict) or r.get("id") not in by_id or not isinstance(r.get("pos"), int):
                raise PlanError("each range needs id, pos and data")
            try:
                data = base64.b64decode(r.get("data") or "", validate=True)
            except (ValueError, TypeError):
                raise PlanError("range data must be base64")
            if len(data) > MAX_RANGE:
                raise PlanError("a range is too long")
            sess.ranges.setdefault(r["id"], Ranges(by_id[r["id"]].size)).add(r["pos"], data)

        need: list[dict] = []
        infos: dict[str, CameraInfo] = {}
        budget = ROUND_BYTES
        for g in sess.groups:
            try:
                infos[g.id] = read_set(g, sess.ranges)
            except NeedRange as nr:
                if nr.length > budget and need:
                    continue  # next round
                budget -= nr.length
                # Insta360 footers are 6 bytes: ask for a little more around them so the walk needs fewer rounds
                pos, ln = nr.pos, nr.length
                if ln < 4096:
                    pos, ln = max(0, nr.pos + nr.length - 4096), 4096
                need.append({"id": nr.file_id, "pos": pos, "len": min(ln, by_id[nr.file_id].size - pos)})
        if need:
            return {"v": PLAN_VERSION, "plan_id": sess.id, "need": need}
        result = build_plan(sess.groups, infos, sess.today, places_on_day, place_names)
        result["plan_id"] = sess.id
        with self._lock:
            self._sessions.pop(sess.id, None)
        return result


def build_plan(groups: list[Group], infos: dict[str, CameraInfo], today: str, places_on_day: PlacesOnDay | None,
               place_names: PlaceNames | None) -> dict:
    """The app's AutoFolderService.plan without the phone location (user decision D3)."""
    facts = [SetFacts(set_id=g.id, day=infos[g.id].day or today, info=infos[g.id]) for g in groups]
    options: dict[str, list[str]] = {}
    source: dict[str, str] = {}
    cache: dict[str, list[str]] = {}

    def geocode(lat: float, lon: float) -> list[str]:
        key = f"{lat:.2f},{lon:.2f}"
        if key not in cache:
            names: list[str] = []
            if place_names is not None:
                try:
                    names = place_names(round(lat, 2), round(lon, 2))
                except Exception:  # noqa: BLE001 - a lookup failure only leaves the place out
                    names = []
            cache[key] = clean_places(names)
        return cache[key]

    for day in dict.fromkeys(f.day for f in facts):
        gps = next((f.info for f in facts if f.day == day and f.info.has_gps), None)
        if gps is not None:
            options[day] = geocode(gps.lat, gps.lon)
            source[day] = "photo GPS" if options[day] else "photo GPS, no place name"
        else:
            names: list[str] = []
            if places_on_day is not None:
                try:
                    names = places_on_day(day)
                except Exception:  # noqa: BLE001
                    names = []
            options[day] = clean_places(names)
            source[day] = "your Immich photos that day" if options[day] else "no GPS, no Immich photos with a place that day"

    plan = plan_folders(facts, {d: (o[0] if o else None) for d, o in options.items()})
    no_place = plan_folders(facts, {})
    alternatives: dict[str, list[str]] = {}
    for f in facts:
        proposed, base = plan[f.set_id], no_place[f.set_id]
        lst = alternatives.setdefault(proposed, [proposed])
        for name in [sanitize_folder_name(f"{p} {base}") for p in options.get(f.day, [])] + [base]:
            if name not in lst:
                lst.append(name)
    out_groups = []
    for g, f in zip(groups, facts):
        folder = plan[g.id]
        out_groups.append({
            "id": g.id,
            "dir": g.dir,
            "files": [{"id": x.id, "name": x.name, "path": x.path, "size": x.size, "trigger": x.id in g.triggers,
                       "immich": is_native_immich(x.name)} for x in g.files],
            "folder": folder,
            "destination": {"path": folder},
            "alternatives": alternatives[folder][1:],
            "day": f.day,
            "camera": short_camera_name(f.info.model, f.info.make),
            "place_source": source.get(f.day, ""),
        })
    grouped = {x.id for g in groups for x in g.files}
    return {"v": PLAN_VERSION, "groups": out_groups, "skipped": [], "grouped": len(grouped)}


# ------------------------------------------------------------------------------------------------ place lookups ---


def places_on_day_from(client, utc_offset_min: int = 0) -> PlacesOnDay:
    """Cities of the person's own Immich photos taken that local day, most common first (the app's placesOnDay).
    utc_offset_min = local time minus UTC (-300 for UTC-5; JavaScript's getTimezoneOffset() has the opposite sign)."""

    def lookup(day: str) -> list[str]:
        d = datetime.fromisoformat(day) - timedelta(minutes=utc_offset_min)
        body = client.search_metadata({"takenAfter": d.isoformat() + "Z", "takenBefore": (d + timedelta(days=1)).isoformat() + "Z",
                                       "withExif": True, "size": 250})
        items = (body.get("assets") or {}).get("items") or []
        cities = collections.Counter(((a.get("exifInfo") or {}).get("city")) for a in items)
        states = collections.Counter(((a.get("exifInfo") or {}).get("state")) for a in items)
        cities.pop(None, None)
        states.pop(None, None)
        return [c for c, _ in cities.most_common()] + [s for s, _ in states.most_common()]

    return lookup


def place_names_from(reverse_geocode: Callable[[float, float], list[dict]]) -> PlaceNames:
    """Coordinates -> names best first, from Immich's own reverse geocoder (no third party): city, then state."""

    def lookup(lat: float, lon: float) -> list[str]:
        out = []
        for r in reverse_geocode(lat, lon) or []:
            for k in ("city", "state", "country"):
                if r.get(k):
                    out.append(r[k])
        return out

    return lookup
