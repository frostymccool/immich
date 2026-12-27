"""Entry point: wires config, state, Immich client, worker, sweep, HTTP server."""

from __future__ import annotations

import logging
import json
import os
import signal
import sys
import threading
import time

from bridge import __version__
from bridge.config import Config, ConfigError
from bridge.autofix import AutoFix
from bridge.stacks import RawStacker
from bridge.links import LinkImports, Person
from bridge.mqtt import MqttPublisher, listen as mqtt_listen
from bridge import envelope
from bridge.pressure import PRESSURE
from bridge.house_users import HouseUsers
from bridge.geofix import GeoFix, clip_embedder
from bridge.immich import DEFAULT_EXTENSIONS, ImmichClient, ImmichError
from bridge import routines as routines_mod
from bridge.logbuffer import RingLogHandler
from bridge.manager import UserManager
from bridge.router import Router
from bridge.server import serve
from bridge.upload_api import UploadRoutes
from bridge.upload_problems import UploadProblems
from bridge.upload_proxy import CopypartyIdentity, UploadProxy, UploadStore, parse_trusted, person_volume
from bridge.upload_receipts import Receipts
from bridge.settings import SettingsStore
from bridge.state import StateStore
from bridge.scanner import is_within_dirs
from bridge.users import MAIN_ID, UsersError, UsersStore
from bridge.worker import ImportWorker

log = logging.getLogger("bridge")


def resolve_extensions(cfg: Config, client: ImmichClient) -> set[str]:
    """Explicit config wins; otherwise ask Immich, with retries, then fall
    back to a builtin list so a temporarily-down Immich doesn't stop startup
    (failed imports are retried by the sweep anyway)."""
    if cfg.include_extensions:
        log.info("using configured extensions: %s", sorted(cfg.include_extensions))
        return cfg.include_extensions
    for attempt in range(3):
        try:
            exts = client.supported_extensions()
            log.info("Immich reports %d supported media extensions", len(exts))
            return exts
        except ImmichError as ex:
            log.warning("media-types fetch failed (attempt %d/3): %s", attempt + 1, ex)
            time.sleep(2 * (attempt + 1))
    log.warning("falling back to builtin extension list (%d entries)", len(DEFAULT_EXTENSIONS))
    return set(DEFAULT_EXTENSIONS)


def main() -> int:
    try:
        cfg = Config.from_env()
    except ConfigError as ex:
        print(f"config error: {ex}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Recent log lines are also kept in memory for the web page's log viewer. The
    # handler takes everything; the root logger's level still decides what exists.
    logs = RingLogHandler()
    logging.getLogger().addHandler(logs)
    log.info("copyparty-immich-bridge %s (build %s) starting", __version__, cfg.build or "unknown")
    log.info("watching %s -> %s", cfg.watch_dirs, cfg.immich_url)

    # The other people (empty/absent file = the single-user install this has always been). An unreadable file
    # stops the start on purpose: guessing "no users" would pour everybody's files into the main account.
    data_dir = os.path.dirname(cfg.state_db) or "."
    users = UsersStore(cfg.users_file or os.path.join(data_dir, "users.json"), cfg.browse_roots)
    try:
        users.load()
    except UsersError as ex:
        print(f"users file error: {ex}", file=sys.stderr)
        return 2
    if users.users() and not cfg.token:
        log.error("several users are configured but BRIDGE_TOKEN is not set: /hook is refused until it is")

    state = StateStore(cfg.state_db)
    client = ImmichClient(cfg.immich_url, cfg.api_key, cfg.device_id, verify_tls=cfg.verify_tls, upload_timeout=cfg.upload_timeout)
    allowed = resolve_extensions(cfg, client)

    stop_event = threading.Event()
    wake_sweep = threading.Event()  # "scan now", or settings changed

    # Saved settings must be applied BEFORE the first sweep, so it uses them.
    settings = SettingsStore(cfg, cfg.settings_file, cfg.browse_roots, on_change=lambda: (holder[0].people.invalidate() if holder else None, wake_sweep.set()))
    settings.load()
    if cfg.token:
        log.info("web page: http://<host>:%d/ (token required)", cfg.bind_port)
    else:
        log.warning("BRIDGE_TOKEN is not set: the settings web page is switched off; /hook is unauthenticated")

    holder: list[UserManager] = []
    # main's folders: WATCH_DIRS, or in folder-per-person mode only its own `name-<its id>` folder
    router = Router(lambda: holder[0].people.main_dirs() if holder else cfg.watch_dirs, users, claims_db=os.path.join(data_dir, "router.db"),
                    strict=lambda: bool(holder and holder[0].people.enabled))
    manager = UserManager(cfg, users, router, allowed)
    holder.append(manager)
    manager.wake = wake_sweep.set
    log.info("folder-per-person: %s", {"off": "switched off", "": "automatic (on as soon as a firstname-<immich id> folder appears in the mounted data folder)"}.get(cfg.people_root, cfg.people_root + " (set)"))
    house = HouseUsers(os.path.join(data_dir, "house.json"), os.path.join(data_dir, "house.token"),
                       lambda: cfg.house_api_url, lambda: cfg.house_group, manager.emails)
    manager.house = house
    worker = manager.start_main(state, client).worker
    manager.start_all()
    threading.Thread(target=manager.check_identities, name="immich-checks", daemon=True).start()
    for u in users.users():
        log.info("user %s: %s (%s)", u.id, ", ".join(u.folders), "paused" if u.paused else "running")

    def sweep_loop() -> None:
        while not stop_event.is_set():
            try:
                manager.sweep_all()
            except Exception:
                log.exception("sweep failed")
            # interval 0 = no periodic sweep: only wake on "scan now" / a settings change
            wake_sweep.wait(cfg.sweep_interval if cfg.sweep_interval > 0 else None)
            wake_sweep.clear()

    threading.Thread(target=sweep_loop, name="sweep", daemon=True).start()
    threading.Thread(target=house.run, args=(stop_event,), name="house", daemon=True).start()
    threading.Thread(target=mqtt_listen, name="house-notices", daemon=True,
                     args=(lambda: cfg.mqtt_url, lambda: cfg.house_event_topic if house.active() else "", house.wake.set, stop_event)).start()

    if cfg.paused:
        log.warning("imports are PAUSED (saved setting) - press Resume on the web page to continue")
    # "Fix locations": places/time zones accepted on the page travel with the file as an XMP sidecar at import
    # look-alike groups: Immich's own CLIP model through its machine-learning service (off when IMMICH_ML_URL is empty)
    clip_model = os.environ.get("IMMICH_CLIP_MODEL", "").strip() or "ViT-B-32__openai"
    geofix = GeoFix(os.path.join(data_dir, "geofix.db"), lambda: settings.browse_roots, lambda: worker.allowed_extensions,
                    embed=clip_embedder(os.environ.get("IMMICH_ML_URL", ""), clip_model), embed_model=clip_model)
    ImportWorker.geofix = geofix
    # Main account only: other people's libraries are never changed without their own say-so
    autofix = AutoFix(os.path.join(data_dir, "autofix.db"), geofix, state, client, embed=geofix._embed)
    geofix.autofix = autofix
    autofix.enabled = lambda: cfg.auto_fix

    def auto_fix_loop() -> None:
        while not stop_event.wait(300):
            if cfg.auto_fix and not cfg.paused and worker.queue_size == 0:  # imports first
                try:
                    autofix.run_once()
                except Exception:
                    log.exception("auto-fix pass failed")

    threading.Thread(target=auto_fix_loop, name="auto-fix", daemon=True).start()

    # Each camera RAW stacked behind its JPG (main account; the first sweep covers the whole library)
    stacker = RawStacker(os.path.join(data_dir, "stacks.db"), client, busy=lambda: PRESSURE.busy)
    stacker.enabled = lambda: cfg.stack_raw
    geofix.stacker = stacker

    def stack_loop() -> None:
        while not stop_event.wait(600):
            if cfg.stack_raw and not cfg.paused and worker.queue_size == 0:  # imports first
                try:
                    stacker.run_once()
                except Exception:
                    log.exception("RAW stacking sweep failed")

    threading.Thread(target=stack_loop, name="raw-stacks", daemon=True).start()

    # The nightly review (01:00 Pacific, no language model): what went wrong, by kind, and whether code handles it
    routines = routines_mod.Routines(os.path.join(data_dir, "routines.db"))

    def people_states() -> list:
        return [r.state for r in manager.runtimes()] if hasattr(manager, "runtimes") else [state]

    routines.add_source("imports", lambda a, b: routines_mod.tally(
        routines_mod.import_kind(e) for st in people_states() for e in st.failed_between(a, b)))
    routines.add_source("corrections", lambda a, b: routines_mod.tally(
        routines_mod.autofix_kind(r) for r in (autofix.waiting_between(a, b) if cfg.auto_fix else [])))
    routines.add_source("log", routines_mod.log_source(logs))

    # Back off while Immich or its server is overloaded; say so on MQTT and the page
    PRESSURE._ping = client.ping
    PRESSURE.start()

    links_box: list = []  # the link importer is made further down; MQTT may ask before that
    uploads_box: list = []  # same for the browser-upload proxy

    def snapshot() -> dict:
        b = PRESSURE.describe()
        counts = state.counts()
        try:
            auto = autofix.describe(0)["counts"]
        except Exception:
            auto = {}
        queue = sum(r.worker.queue_size for r in manager.runtimes()) if hasattr(manager, "runtimes") else worker.queue_size
        out = {"device/version": __version__, "state/queue": str(queue), "state/paused": "ON" if cfg.paused else "OFF",
               "state/backoff": "ON" if b["busy"] else "OFF", "state/backoff_reason": b["reason"] or "none",
               "state/backoff_until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(b["until"])) if b["until"] else "none",
               "state/imported_total": str(counts.get("imported", 0)), "state/autofix": auto}
        if uploads_box:
            try:
                out["state/uploads"] = uploads_box[0].summary()
            except Exception:  # never let a counter stop the MQTT thread (it catches only OSError/ValueError)
                log.debug("upload summary unavailable", exc_info=True)
        if links_box:
            try:
                out["state/links"] = links_box[0].summary()
            except Exception:
                log.debug("link summary unavailable", exc_info=True)
        out["state/summary"] = {k.split("/")[-1]: v for k, v in out.items()}
        return out

    def register() -> str | None:
        if not cfg.public_url:
            return None
        root = "ImmichBridge/" if cfg.mqtt_legacy or not cfg.mqtt_envelope_root else cfg.mqtt_envelope_root + "/"
        return json.dumps({"name": "immich-bridge", "llms_txt_url": cfg.public_url + "/llms.txt", "html_url": cfg.public_url + "/",
                           "mqtt_prefix": root})

    # The legacy tree. Switched off (mqtt_legacy false) it is retired: its retained topics are cleared once.
    mqtt = MqttPublisher(lambda: cfg.mqtt_url, snapshot, register=lambda: register() if cfg.mqtt_legacy else None,
                         prefix=lambda: "ImmichBridge/" if cfg.mqtt_legacy else "",
                         retired=lambda: "" if cfg.mqtt_legacy else "ImmichBridge/")
    mqtt.start()

    # The same state as envelope topics (one configurable root, JSON envelope, offset times), in parallel
    # with the legacy topics above. Its own connection, because MQTT allows one last will per connection.
    def envelope_snapshot() -> dict:
        envelope.use_zone(cfg.mqtt_envelope_tz)
        legacy = snapshot()
        b = PRESSURE.describe()
        out = {"state": envelope.state(__version__, int(legacy["state/queue"]), cfg.paused, b, state.counts(),
                                       legacy.get("state/autofix"), legacy.get("state/links"), legacy.get("state/uploads")),
               "ai/profile": envelope.ai_profile()}
        counted = routines.payload(envelope.local_time)  # nothing until the first nightly review
        if counted is not None:
            out["routines"] = envelope.envelope(**counted)
        return out

    mqtt_env = MqttPublisher(lambda: cfg.mqtt_url, envelope_snapshot, prefix=lambda: cfg.mqtt_envelope_root + "/" if cfg.mqtt_envelope_root else "",
                             online=lambda: (envelope.use_zone(cfg.mqtt_envelope_tz), ("online", envelope.online(True)))[1], will=lambda: ("online", envelope.online(False)), tag="-env",
                             register=lambda: None if cfg.mqtt_legacy else register())
    mqtt_env.start()
    geofix.mqtt = mqtt

    def on_backoff(info: dict) -> None:
        mqtt.event("warn" if info["busy"] else "info",
                   f"backing off: {info['reason']}" if info["busy"] else "Immich is healthy again: imports and corrections resumed")
        mqtt.refresh()

    PRESSURE.listeners.append(on_backoff)
    # Shared albums pasted as a link: downloaded into the person's own folder, imported, then the NAS copy is tidied
    def link_person(uid: str) -> Person | None:
        rt = manager.runtime(uid)
        if rt is None:
            return None
        folders = manager.router.folders_of(uid)
        prio = [d for d in (rt.view.priority_dirs or []) if is_within_dirs(d, folders)] if uid == MAIN_ID else []
        folder = (prio or folders or [""])[0]
        return Person(uid, folder, lambda path, source: manager.enqueue(path, source), rt.client, rt.state)

    def corrections_done(uid: str, asset_id: str) -> bool:
        if uid != MAIN_ID or not cfg.auto_fix:
            return True  # nothing will correct it later, so the NAS copy is no longer needed
        return autofix.status_of(asset_id) in ("applied", "has_place")

    def correction_of(uid: str, asset_id: str) -> str | None:
        if uid != MAIN_ID or not cfg.auto_fix:
            return None
        return autofix.stage_of(asset_id)

    def link_event(level: str, msg: str) -> None:
        mqtt.event(level, msg)
        mqtt.refresh()

    links = LinkImports(os.path.join(data_dir, "links.db"), link_person, corrections_done, correction_of=correction_of,
                        recheck_s=lambda: cfg.link_recheck_hours * 3600,
                        can_check=lambda: not cfg.paused and not PRESSURE.describe()["busy"], on_event=link_event)
    links_box.append(links)

    def link_cleanup_loop() -> None:
        while not stop_event.wait(600):
            try:
                links.cleanup()
            except Exception:
                log.exception("shared-link tidy-up failed")
            try:
                links.check_due()  # imported links are read again for files added since
            except Exception:
                log.exception("checking shared links for new files failed")

    threading.Thread(target=link_cleanup_loop, name="link-cleanup", daemon=True).start()
    uploads = None
    if cfg.copyparty_url:
        def volume_of(uid: str) -> str | None:
            # the person's copyparty volume, only from their own bridge record (folder <name>-<their Immich id>)
            if uid == MAIN_ID:
                rt = manager.runtime(uid)
                iid = str(((rt.worker.immich_user if rt else None) or {}).get("id") or "")
                folders = manager.people.main_dirs()
            else:
                u = manager.users.get(uid)
                if u is None:
                    return None
                iid, folders = u.immich_id, u.folders
            return person_volume(folders, iid)

        identity = (CopypartyIdentity(cfg.copyparty_identity_key_file, cfg.copyparty_user_header)
                    if cfg.copyparty_identity_key_file else None)
        proxy = UploadProxy(cfg.copyparty_url, UploadStore(os.path.join(data_dir, "uploads.json")),
                            verify_tls=cfg.copyparty_verify_tls, receipts=Receipts(os.path.join(data_dir, "receipts.db")),
                            identity=identity, volume_of=volume_of)

        def api_key_of(uid: str) -> str:
            if uid == MAIN_ID:
                return cfg.api_key
            u = manager.users.get(uid)
            return u.api_key if u else ""

        def upload_status(uid: str, rel: str, size: int) -> dict:
            """Where a browser upload is now, from the bridge's own records (see UploadRoutes._status)."""
            rt = manager.runtime(uid)
            ext = os.path.splitext(rel)[1].lstrip(".").lower()
            immich_type = rt is None or ext in (rt.worker.allowed_extensions or set())
            out = {"stage": "on_copyparty", "detail": "", "immich_type": immich_type}
            for folder in manager.router.folders_of(uid):
                path = os.path.normpath(os.path.join(folder, rel))
                if not path.startswith(folder.rstrip("/") + "/"):
                    continue
                try:
                    if os.path.getsize(path) != size:
                        continue
                except OSError:
                    continue
                out["stage"] = "on_nas"
                rec = rt.state.get(path) if rt else None
                if rec is None:
                    return out
                if rec.status in ("imported", "duplicate"):
                    out["stage"] = rec.status
                    stage = correction_of(uid, rec.asset_id) if rec.asset_id else None
                    if stage == "done":
                        out["stage"] = "corrected"
                    elif stage:
                        out["detail"] = "correction " + stage
                elif rec.status == "skipped" and not immich_type:
                    out["stage"], out["detail"] = "not_taken", rec.error or ""
                elif rec.status in ("failed", "skipped"):
                    out["stage"], out["detail"] = "failed", rec.error or rec.status
                return out
            return out

        uploads_box.append(proxy)
        proxy.event = lambda level, msg: (mqtt.event(level, msg), mqtt.refresh())
        uploads = UploadRoutes(proxy, lambda: cfg.immich_url, lambda: cfg.verify_tls, parse_trusted(cfg.trusted_proxies),
                               manager.describe, api_key_of=api_key_of, status_of=upload_status,
                               house_signin=lambda: cfg.house_signin, house_person=manager.house_person,
                               problems=UploadProblems(os.path.join(data_dir, "upload_problems.db")))
        log.info("browser uploads on: copyparty at %s, trusted proxies %s, %s", cfg.copyparty_url,
                 ", ".join(cfg.trusted_proxies) or "none",
                 "copyparty is told who each person is" if proxy.identity_active()
                 else "each person's own copyparty login")
    routines.add_source("links", links.problems)
    upload_problems = getattr(uploads, "problems", None)  # the browser-upload part's own record; None when uploads are off
    # it counts per clock hour, so it is asked in whole hours; the hour still running is counted the next night
    routines.add_source("uploads", (lambda a, b: upload_problems.counts(a // 3600 * 3600, b // 3600 * 3600))
                        if upload_problems is not None else None)
    threading.Thread(target=routines.run, args=(stop_event, lambda: mqtt_env.refresh()), name="nightly-review", daemon=True).start()
    httpd = serve(cfg, state, worker, settings, logs, scan_now=wake_sweep.set, manager=manager, geofix=geofix, links=links,
                  uploads=uploads)

    def shutdown(signum, frame) -> None:
        log.info("signal %d — shutting down", signum)
        stop_event.set()
        PRESSURE.stop()
        mqtt.stop()
        mqtt_env.stop()
        wake_sweep.set()
        manager.stop_all()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    httpd.serve_forever()
    manager.close_all()
    router.close()
    autofix.close()
    routines.close()
    stacker.close()
    geofix.close()
    state.close()
    client.close()
    log.info("bye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
