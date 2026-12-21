"""An envelope convention for the bridge's MQTT state (one configurable root, JSON envelope, offset times).

Published IN PARALLEL with the legacy `ImmichBridge/...` topics, which stay unchanged until their sunset. Off unless
`mqtt_envelope_root` (env MQTT_ENVELOPE_ROOT) is set, e.g. `myhost/immich-bridge`: the whole root is that one value,
so a convention flip (host-first <-> service-first) is a setting change, not a code change.

  <root>/online   retained {"schema_version","timestamp","online":true}; last will the same with online:false
                  (an LWT is fixed at connect time, so its timestamp is the connect time: treat it as static)
  <root>/state    retained every 60 s: the envelope below (schema_version, times with a numeric UTC offset
                  in the zone set by `mqtt_envelope_tz`, unit suffixes: _count, _bytes, _bps)
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

SCHEMA_VERSION = "1.0.0"
ZONE = ZoneInfo("UTC")
_ISO_Z = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")


def use_zone(name: str) -> None:
    """Times are written in this IANA zone (setting mqtt_envelope_tz); an unknown name keeps the current one."""
    global ZONE
    try:
        ZONE = ZoneInfo(name or "UTC")
    except (ValueError, KeyError, OSError):
        pass


def local_time(ts: float | None = None) -> str:
    """ISO 8601 with the zone's numeric offset (DST-aware), e.g. 2026-12-10T23:38:19-08:00."""
    return datetime.fromtimestamp(time.time() if ts is None else ts, ZONE).isoformat(timespec="seconds")


def as_local(value) -> str | None:
    """A legacy time value ('...Z', unix seconds, 'none'/''/None) as an offset string in ZONE, or None."""
    if value in (None, "", "none", 0):
        return None
    if isinstance(value, (int, float)):
        return local_time(float(value))
    if isinstance(value, str) and _ISO_Z.match(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ZONE).isoformat(timespec="seconds")
    return value


def envelope(**fields) -> str:
    return json.dumps({"schema_version": SCHEMA_VERSION, "timestamp": local_time(), **fields})


def ai_profile() -> str:
    """<root>/ai/profile: the LLM calls this service makes. The bridge makes none (its look-alike matching uses Immich's
    own local CLIP model, not a language model), so calls is empty and there is no ai/usage topic."""
    return envelope(calls=[], budget_tokens=0)


def online(up: bool) -> str:
    return envelope(online=up)


def _counts(d: dict | None) -> dict:
    return {f"{k}_count": v for k, v in (d or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def state(version: str, queue: int, paused: bool, backoff: dict, counts: dict, autofix: dict | None,
          links: dict | None, uploads: dict | None) -> str:
    """The <root>/state payload, built from the same values as the legacy topics."""
    out = {"version": version, "queue_count": int(queue), "paused": bool(paused), "backoff": bool(backoff.get("busy")),
           "backoff_reason": backoff.get("reason") or None, "backoff_until": as_local(backoff.get("until")),
           "imported_count": int(counts.get("imported", 0)), "already_in_immich_count": int(counts.get("duplicate", 0)),
           "failed_count": int(counts.get("failed", 0)), "autofix": _counts(autofix)}
    if links is not None:
        out["links"] = {**_counts(links), "last_check": as_local(links.get("last_check")),
                        "next_check": as_local(links.get("next_check")), "last_found_at": as_local(links.get("last_found_at"))}
    if uploads is not None:
        out["uploads"] = {"people_uploading_count": uploads.get("people_uploading", 0), "upload_bps": uploads.get("bytes_per_s", 0),
                          "files_confirmed_count": uploads.get("files_confirmed", 0), "chunks_count": uploads.get("chunks", 0),
                          "uploaded_bytes": uploads.get("bytes", 0), "failures_count": uploads.get("failures", 0),
                          "needs_password_count": uploads.get("needs_password", 0)}
    return envelope(**out)
