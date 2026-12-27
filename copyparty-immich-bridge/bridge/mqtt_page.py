"""GET /mqtt: the bridge's MQTT topics as a page. Open: no secrets, no paths.

Header (service, owner, last updated), a topics table (topic, description, example payload, retained, TTL, legacy
flag), dependencies, and a changelog, newest first.
"""

from __future__ import annotations

import html
import json

from bridge import __version__, envelope

LEGACY_RETIRES = "as soon as nothing reads it; its retained messages are then cleared"

# (suffix, description, example payload) for the legacy tree, all retained except the event
LEGACY = [
    ("node", "ON while connected; last will OFF", "ON"),
    ("state/updated", "time of the last refresh (UTC, Z)", "2026-12-10T07:38:19Z"),
    ("device/version", "software version", __version__),
    ("state/queue", "files waiting to be imported (all people)", "0"),
    ("state/paused", "ON | OFF: paused by the user", "OFF"),
    ("state/backoff", "ON | OFF: holding off because Immich or its server is overloaded", "OFF"),
    ("state/backoff_reason", "why, in words (none when not backing off)", "none"),
    ("state/backoff_until", "next check while backing off (UTC, Z) or none", "none"),
    ("state/imported_total", "files imported by the bridge (all people)", "2286"),
    ("state/autofix", "JSON counts of automatic place/time corrections", '{"applied": 412, "review": 9}'),
    ("state/links", "JSON counts of watched shared links (UTC times)", '{"imports": 1, "watching": 1, "link_ok": 1}'),
    ("state/uploads", "JSON counts of browser uploads (only when uploads are on)", '{"people_uploading": 0, "bytes_per_s": 0}'),
    ("state/summary", "JSON with all of the above", '{"queue": "0", "paused": "OFF", ...}'),
]

CHANGELOG = [
    ("2026-12-27", "<root>/routines: counts from the nightly review (kinds of trouble still open, kinds code now handles)."),
    ("2026-12-21", "<root>/ai/profile: declares that the bridge calls no language model (calls: [])."),
    ("2026-12-18", "Envelope topics live. Legacy ImmichBridge/ tree: switched off as soon as nothing reads it (setting "
                   "mqtt_legacy), and its retained messages are cleared then, so nothing stale stays on the broker."),
    ("2026-12-14", "The broker address in the header is a link to that machine."),
    ("2026-12-10", "Envelope topics <root>/online and <root>/state (root set by mqtt_envelope_root), "
                   "published next to the legacy tree; this page."),
    ("2026-11-29", "ImmichBridge/state/uploads (browser uploads, bridge 0.14.0)."),
    ("2026-11-28", "ImmichBridge/state/links and link events (watched shared links, bridge 0.13.0)."),
    ("2026-11-23", "First topics: ImmichBridge/node, state/*, device/version, event (bridge 0.7.0)."),
]


def rows(root: str) -> list[dict]:
    out = []
    if root:
        out += [
            {"topic": f"{root}/online", "desc": "availability; last will has online:false (fixed at connect time)",
             "example": envelope.online(True), "retained": True, "ttl": "static", "legacy": False},
            {"topic": f"{root}/state", "desc": "the bridge's state as one envelope (offset times, unit suffixes)",
             "example": json.dumps(json.loads(envelope.state(__version__, 0, False, {"busy": False}, {"imported": 2286, "duplicate": 8178},
                                                             {"applied": 412}, {"imports": 1, "watching": 1, "last_check": None}, None)), indent=1),
             "retained": True, "ttl": "5 min (refreshed every 60 s)", "legacy": False},
            {"topic": f"{root}/ai/profile", "desc": "LLM calls this service makes: none (calls is empty, so there is no ai/usage topic)",
             "example": envelope.ai_profile(), "retained": True, "ttl": "5 min (refreshed every 60 s)", "legacy": False},
            {"topic": f"{root}/routines", "desc": "nightly review (01:00 US Pacific, no language model): kinds of trouble no code "
                                                  "recovers from yet (open) and kinds a tested routine handles (built); counts only",
             "example": envelope.envelope(open=3, built=1, reviewed_at="2026-12-28T01:00:00-08:00"), "retained": True,
             "ttl": "1 day (refreshed every 60 s; changes after each review)", "legacy": False},
        ]
    out += [{"topic": "ImmichBridge/" + t, "desc": d, "example": ex, "retained": True, "ttl": "5 min (refreshed every 60 s)",
             "legacy": True} for t, d, ex in LEGACY]
    out.append({"topic": "ImmichBridge/event", "desc": "JSON {t, level, src, msg}: backing off, resuming, shared-link news",
                "example": '{"t": "2026-12-10T07:38:19Z", "level": "info", "src": "bridge", "msg": "..."}',
                "retained": False, "ttl": "-", "legacy": True})
    return out


_SERVICE_PORTS = {"1883", "8883", "22", "53"}  # not web ports: link the host itself


def broker_link(broker: str) -> str:
    """The broker address as a link to that machine (MQTT ports are not web pages, so http://<host>/)."""
    if not broker:
        return "switched off"
    host, _, port = broker.rpartition(":") if broker.count(":") == 1 else (broker, "", "")
    target = f"http://{host}/" if not port or port in _SERVICE_PORTS else f"http://{host}:{port}/"
    return f'<a href="{html.escape(target)}">{html.escape(broker)}</a>'


def status(legacy: bool, root: str, legacy_on: bool) -> str:
    if not legacy:
        return "current"
    return "legacy, switched off " + html.escape(LEGACY_RETIRES) if root and legacy_on else "legacy"


def render(root: str, owner: str, legacy_on: bool, broker: str, build: str) -> str:
    e = html.escape
    trs = "".join(
        f"<tr><td class=t>{e(r['topic'])}</td><td>{e(r['desc'])}</td><td><pre>{e(r['example'])}</pre></td>"
        f"<td>{'yes' if r['retained'] else 'no'}</td><td>{e(r['ttl'])}</td>"
        f"<td>{status(r['legacy'], root, legacy_on)}</td></tr>"
        for r in rows(root) if legacy_on or not r["legacy"])
    if not root:
        note = ("<p class=warn>The envelope topics are switched off on this bridge (setting "
                "<code>mqtt_envelope_root</code> is empty), so only the legacy tree is published.</p>")
    elif not legacy_on:
        note = "<p class=muted>The legacy ImmichBridge/ tree is retired: no longer published and cleared from the broker.</p>"
    else:
        note = ("<p class=muted>The legacy ImmichBridge/ tree is still published for readers that have not moved yet; it is "
                "switched off " + html.escape(LEGACY_RETIRES) + ".</p>")
    log = "".join(f"<li>{e(d)}: {e(c)}</li>" for d, c in CHANGELOG)
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>immich-bridge MQTT</title><style>
:root{{--bg:#fff;--fg:#1b1f24;--muted:#5b6470;--line:#d9dee5;--warn:#9a5b00}}
@media (prefers-color-scheme:dark){{:root{{--bg:#11151a;--fg:#e6e9ed;--muted:#9aa4af;--line:#2a313a;--warn:#e5a73a}}}}
body{{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:16px;margin:20px 0 6px}} .muted{{color:var(--muted)}} .warn{{color:var(--warn)}}
.scroll{{overflow-x:auto}} table{{border-collapse:collapse;min-width:640px;font-size:13px}}
td,th{{border-top:1px solid var(--line);padding:6px;vertical-align:top;text-align:left}}
td.t{{font-family:ui-monospace,monospace;overflow-wrap:anywhere;min-width:12em}}
pre{{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;max-width:28em}} code{{overflow-wrap:anywhere}}
</style></head><body>
<h1>immich-bridge</h1>
<p class=muted>Owner: {e(owner) if owner else 'not set (setting mqtt_owner)'} · version {e(__version__)}{' · build ' + e(build) if build else ''} ·
last updated {e(CHANGELOG[0][0])} (topics) · broker {broker_link(broker)} ·
<a href="/llms.txt">llms.txt</a></p>
{note}
<h2>Topics</h2><div class=scroll><table><tr><th>Topic</th><th>Description</th><th>Example payload</th><th>Retained</th>
<th>TTL</th><th>Status</th></tr>{trs}</table></div>
<h2>Commands</h2><p>None: the bridge subscribes to nothing.</p>
<h2>Dependencies</h2><p>Inbound: none (no subscriptions). Outbound (readers): anything on the broker, e.g. host
monitors (backoff, version), home dashboards (state), a network device index (register message).</p>
<h2>Changelog</h2><ul>{log}</ul>
</body></html>"""
