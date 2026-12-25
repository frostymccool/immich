"""Environment-variable configuration for the bridge."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from bridge.scanner import is_within_dirs

VALID_POST_IMPORT_ACTIONS = ("keep", "move", "delete")


class ConfigError(Exception):
    pass


def _split_list(raw: str) -> list[str]:
    """Splits on commas or colons, drops empties and whitespace."""
    parts: list[str] = []
    for chunk in raw.replace(":", ",").split(","):
        chunk = chunk.strip()
        if chunk:
            parts.append(chunk)
    return parts


def _people_root_env(raw: str) -> str:
    """'' = auto-detect, 'off' = disabled, otherwise an explicit folder."""
    raw = raw.strip()
    if not raw:
        return ""
    return "off" if raw.lower() in ("off", "none", "no", "false") else os.path.normpath(raw)


def _hours(raw: str) -> float:
    """LINK_RECHECK_HOURS: a number of hours, at least 0.5; 0 (or off/never/no) switches the rechecking off."""
    raw = (raw or "").strip().lower()
    if raw in ("off", "never", "no", "false", "0", ""):
        return 0.0 if raw else 6.0
    try:
        return max(0.5, float(raw))
    except ValueError:
        return 6.0


def normalize_ext(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


@dataclass
class Config:
    immich_url: str
    api_key: str
    watch_dirs: list[str]

    # Subfolders of WATCH_DIRS whose files are imported FIRST (e.g. the folder the
    # phone app uploads into). Everything else under WATCH_DIRS is still imported,
    # just after them. Empty = no preference.
    priority_dirs: list[str] = field(default_factory=list)

    # Maps a path prefix as seen by copyparty (the hook's "ap") to the prefix
    # where the same volume is mounted in THIS container. Empty = identical.
    path_map: list[tuple[str, str]] = field(default_factory=list)

    # Per extra copyparty container: hook "source" name -> (path prefix inside THAT container, where this
    # container mounts it). Needed because two copyparty containers can both call their volume /w.
    source_maps: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    # Where the other people are stored (their API keys live here: keep it on the state volume).
    users_file: str = ""

    # Folder-per-person mode: a folder whose subfolders are named `<firstname>-<immich user id>`.
    # Empty = detect it automatically in the mounted data folder; "off" = disabled; a path = that folder.
    people_root: str = ""

    sweep_interval: int = 900
    min_file_age: int = 30
    max_attempts: int = 5

    post_import_action: str = "keep"
    move_subdir: str = ".imported"

    album_name: str = ""

    # Imports are paused: nothing new is imported (the file being imported finishes); arrivals keep queuing.
    # Switched from the web page, saved with the other settings so a restart does not silently resume.
    paused: bool = False

    # Also add every imported file to an album named after the folder it sits in (created on demand).
    album_from_folder: bool = True

    # After import, correct place and time zone from the account's own geotagged photos, on strong evidence only.
    auto_fix: bool = False

    # Stack each camera RAW with the JPG/HEIC saved next to it (JPG as the cover), the whole library included.
    stack_raw: bool = True

    # Read every imported shared link again this often for files added since (0 = never), until the link stops working.
    link_recheck_hours: float = 6.0

    # MQTT state/events (mqtt://[user:pass@]host:1883, empty = off) and the URL others reach this page at (for llms.txt)
    mqtt_url: str = ""
    # Topic root for the envelope topics, published next to the legacy ImmichBridge/... ones
    # ("" = off; e.g. "myhost/immich-bridge"). One value, so a convention flip is a setting change.
    mqtt_envelope_root: str = ""
    # IANA zone whose numeric offset the envelope times carry, and the owner named on the /mqtt page
    mqtt_envelope_tz: str = "UTC"
    # Publish the legacy ImmichBridge/... tree too. Off = retired: its retained topics are cleared from the broker.
    mqtt_legacy: bool = True
    mqtt_owner: str = ""
    public_url: str = ""
    home_url: str = ""  # a household home page: puts the shared header on the pages (behind a sign-in proxy)
    house_api_url: str = ""  # follow the household's accounts (bridge/house_users.py); the token is in <state>/house.token
    house_group: str = "home_sites"
    house_event_topic: str = ""  # MQTT topic of its change notices (a hint only)
    house_signin: bool = False  # /upload trusts the sign-in proxy's Remote-Email header instead of asking for a password
    pages_via_proxy: bool = False  # pages opened on the plain port go to public_url (https) instead

    # Explicit extension allow-list; empty = ask Immich /server/media-types.
    include_extensions: set[str] = field(default_factory=set)

    bind_host: str = "0.0.0.0"
    bind_port: int = 8099

    state_db: str = "/data/state.db"

    # Web page / API. Empty token = the page can be viewed but nothing behind it
    # (settings, folder browser, logs) answers, and /hook stays open as before.
    token: str = ""
    settings_file: str = "/data/settings.json"
    # Folders the in-page folder browser may list (and watched folders must sit in).
    browse_roots: list[str] = field(default_factory=list)

    device_id: str = "copyparty-immich-bridge"
    verify_tls: bool = True
    workers: int = 1
    upload_timeout: int = 1800
    log_level: str = "INFO"
    build: str = ""  # commit + date of the installed source, set by the installer (BRIDGE_BUILD)
    # Browser uploads (page -> bridge -> copyparty up2k). Empty COPYPARTY_URL = the upload feature is off. Use the
    # address copyparty sees as the bridge's own (the shared docker network, e.g. http://copyparty:3923).
    copyparty_url: str = ""
    copyparty_verify_tls: bool = True
    # Name the person to copyparty instead of using their password: a root-only file (mounted read-only) holding the
    # secret header name of copyparty's --idp-h-key. Empty = each person saves their own copyparty password.
    copyparty_identity_key_file: str = ""
    copyparty_user_header: str = "X-Bridge-User"  # copyparty's --idp-h-usr
    # Reverse proxies whose X-Forwarded-For is believed (addresses or networks, e.g. the HTTPS front door).
    trusted_proxies: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env

        immich_url = e.get("IMMICH_URL", "").strip().rstrip("/")
        if not immich_url:
            raise ConfigError("IMMICH_URL is required (e.g. http://immich-server:2283)")

        api_key = e.get("IMMICH_API_KEY", "").strip()
        key_file = e.get("IMMICH_API_KEY_FILE", "").strip()
        if not api_key and key_file:
            try:
                with open(key_file, encoding="utf-8") as fh:
                    api_key = fh.read().strip()
            except OSError as ex:
                raise ConfigError(f"cannot read IMMICH_API_KEY_FILE {key_file}: {ex}") from ex
        if not api_key:
            raise ConfigError("IMMICH_API_KEY (or IMMICH_API_KEY_FILE) is required")

        watch_dirs = [d.rstrip("/") or "/" for d in _split_list(e.get("WATCH_DIRS", ""))]
        if not watch_dirs:
            raise ConfigError("WATCH_DIRS is required (comma-separated container paths)")

        priority_dirs = [d.rstrip("/") or "/" for d in _split_list(e.get("PRIORITY_DIRS", ""))]
        for d in priority_dirs:
            if not is_within_dirs(d, watch_dirs):
                raise ConfigError(f"PRIORITY_DIRS entry {d!r} must be inside one of WATCH_DIRS {watch_dirs}")

        path_map: list[tuple[str, str]] = []
        raw_map = e.get("PATH_MAP", "").strip()
        if raw_map:
            for pair in raw_map.split(","):
                pair = pair.strip()
                if not pair:
                    continue
                if "=" not in pair:
                    raise ConfigError(f"PATH_MAP entry {pair!r} must look like /copyparty/prefix=/bridge/prefix")
                src, dst = pair.split("=", 1)
                src, dst = src.strip().rstrip("/"), dst.strip().rstrip("/")
                if not src or not dst:
                    raise ConfigError(f"PATH_MAP entry {pair!r} has an empty side")
                path_map.append((src, dst))

        source_maps: dict[str, list[tuple[str, str]]] = {}
        raw_sm = e.get("SOURCE_MAPS", "").strip()
        for entry in [x.strip() for x in raw_sm.split(",") if x.strip()]:
            # name|/inside-copyparty=/inside-bridge
            if "|" not in entry or "=" not in entry.split("|", 1)[1]:
                raise ConfigError(f"SOURCE_MAPS entry {entry!r} must look like name|/copyparty/prefix=/bridge/prefix")
            name, pair = entry.split("|", 1)
            src, dst = (x.strip().rstrip("/") for x in pair.split("=", 1))
            if not name.strip() or not src or not dst:
                raise ConfigError(f"SOURCE_MAPS entry {entry!r} has an empty part")
            source_maps.setdefault(name.strip(), []).append((src, dst))

        action = e.get("POST_IMPORT_ACTION", "keep").strip().lower()
        if action not in VALID_POST_IMPORT_ACTIONS:
            raise ConfigError(f"POST_IMPORT_ACTION must be one of {VALID_POST_IMPORT_ACTIONS}, got {action!r}")

        include_extensions = {normalize_ext(x) for x in _split_list(e.get("INCLUDE_EXTENSIONS", ""))}
        include_extensions.discard("")

        def _int(name: str, default: int, minimum: int = 0) -> int:
            raw = e.get(name, "").strip()
            if not raw:
                return default
            try:
                val = int(raw)
            except ValueError as ex:
                raise ConfigError(f"{name} must be an integer, got {raw!r}") from ex
            if val < minimum:
                raise ConfigError(f"{name} must be >= {minimum}, got {val}")
            return val

        return cls(
            immich_url=immich_url,
            api_key=api_key,
            watch_dirs=watch_dirs,
            priority_dirs=priority_dirs,
            path_map=path_map,
            source_maps=source_maps,
            users_file=e.get("USERS_FILE", "").strip(),
            people_root=_people_root_env(e.get("PEOPLE_ROOT", "")),
            sweep_interval=_int("SWEEP_INTERVAL_SECONDS", 900),
            min_file_age=_int("MIN_FILE_AGE_SECONDS", 30),
            max_attempts=_int("MAX_ATTEMPTS", 5, minimum=1),
            post_import_action=action,
            move_subdir=e.get("MOVE_SUBDIR", ".imported").strip() or ".imported",
            album_name=e.get("IMMICH_ALBUM_NAME", "").strip(),
            album_from_folder=e.get("ALBUM_FROM_FOLDER", "true").strip().lower() not in ("0", "false", "no", "off"),
            auto_fix=e.get("AUTO_FIX", "false").strip().lower() in ("1", "true", "yes", "on"),
            stack_raw=e.get("STACK_RAW", "true").strip().lower() not in ("0", "false", "no", "off"),
            link_recheck_hours=_hours(e.get("LINK_RECHECK_HOURS", "6")),
            mqtt_url=e.get("MQTT_URL", "").strip(),
            mqtt_envelope_root=e.get("MQTT_ENVELOPE_ROOT", "").strip().strip("/"),
            mqtt_envelope_tz=e.get("MQTT_ENVELOPE_TZ", "UTC").strip() or "UTC",
            mqtt_legacy=e.get("MQTT_LEGACY", "true").strip().lower() not in ("0", "false", "no", "off"),
            mqtt_owner=e.get("MQTT_OWNER", "").strip(),
            public_url=e.get("PUBLIC_URL", "").strip().rstrip("/"),
            home_url=e.get("HOME_URL", "").strip(),
            house_signin=e.get("HOUSE_SIGNIN", "false").strip().lower() in ("1", "true", "yes", "on"),
            pages_via_proxy=e.get("PAGES_VIA_PROXY", "false").strip().lower() in ("1", "true", "yes", "on"),
            include_extensions=include_extensions,
            bind_host=e.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
            bind_port=_int("BIND_PORT", 8099, minimum=1),
            state_db=e.get("STATE_DB", "/data/state.db").strip() or "/data/state.db",
            token=e.get("BRIDGE_TOKEN", "").strip(),
            settings_file=e.get("SETTINGS_FILE", "/data/settings.json").strip() or "/data/settings.json",
            browse_roots=[d.rstrip("/") or "/" for d in _split_list(e.get("BROWSE_ROOTS", ""))],
            device_id=e.get("DEVICE_ID", "copyparty-immich-bridge").strip() or "copyparty-immich-bridge",
            verify_tls=e.get("IMMICH_VERIFY_TLS", "true").strip().lower() not in ("0", "false", "no"),
            workers=_int("WORKERS", 1, minimum=1),
            upload_timeout=_int("UPLOAD_TIMEOUT", 1800, minimum=60),
            log_level=e.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
            build=e.get("BRIDGE_BUILD", "").strip()[:60],
            copyparty_url=e.get("COPYPARTY_URL", "").strip().rstrip("/"),
            copyparty_verify_tls=e.get("COPYPARTY_VERIFY_TLS", "true").strip().lower() not in ("0", "false", "no"),
            copyparty_identity_key_file=e.get("COPYPARTY_IDENTITY_KEY_FILE", "").strip(),
            copyparty_user_header=e.get("COPYPARTY_USER_HEADER", "").strip() or "X-Bridge-User",
            trusted_proxies=[p for p in e.get("TRUSTED_PROXIES", "").replace(",", " ").split() if p],  # IPv6 has colons
        )

    def map_source_path(self, source: str, ap: str) -> str | None:
        """Path translation for a hook from a named extra copyparty; None when that source is unknown."""
        maps = self.source_maps.get(source)
        if maps is None:
            return None
        for src, dst in maps:
            if ap == src or ap.startswith(src + "/"):
                return dst + ap[len(src):]
        return ap

    def map_hook_path(self, ap: str) -> str:
        """Translates a copyparty-container absolute path to a local path."""
        for src, dst in self.path_map:
            if ap == src or ap.startswith(src + "/"):
                return dst + ap[len(src):]
        return ap
