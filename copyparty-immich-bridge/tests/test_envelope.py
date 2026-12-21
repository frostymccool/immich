"""Envelope topics (<root>/online, <root>/state) published beside the legacy ImmichBridge/... ones, and the /mqtt page."""

import json
import re
import threading
import time

import pytest

from bridge import envelope, mqtt_page
from bridge.config import Config
from bridge.mqtt import MqttPublisher
from bridge.server import llms_txt
from bridge.settings import SettingsError, validate
from tests.test_backoff import Broker
from tests.test_webapi import app, call  # noqa: F401  (fixture)

OFFSET = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")


def cfg(**kw):
    return Config(immich_url="http://x", api_key="k", watch_dirs=["/tmp"], **kw)


def test_online_payload_has_schema_and_pacific_offset():
    up, down = envelope.online(True), envelope.online(False)
    for raw, val in ((up, True), (down, False)):
        d = json.loads(raw)
        assert d["schema_version"] == "1.0.0" and d["online"] is val
        assert OFFSET.match(d["timestamp"]) and not d["timestamp"].endswith("Z")


def test_state_payload_uses_unit_suffixes_and_offset_times():
    envelope.use_zone("America/Los_Angeles")
    d = json.loads(envelope.state(
        "1.2.3", 4, True, {"busy": True, "reason": "load", "until": 1796281181}, {"imported": 5, "failed": 1},
        {"applied": 2}, {"imports": 1, "last_check": "2026-12-03T02:36:56Z", "next_check": "none"},
        {"bytes_per_s": 10, "bytes": 99}))
    assert d["schema_version"] == "1.0.0" and OFFSET.match(d["timestamp"])
    assert d["queue_count"] == 4 and d["paused"] is True and d["backoff"] is True
    assert d["imported_count"] == 5 and d["failed_count"] == 1 and d["already_in_immich_count"] == 0
    assert d["autofix"] == {"applied_count": 2}
    assert d["links"]["imports_count"] == 1 and d["links"]["next_check"] is None
    assert d["links"]["last_check"] == "2026-12-02T18:36:56-08:00"
    assert OFFSET.match(d["backoff_until"])
    assert d["uploads"]["upload_bps"] == 10 and d["uploads"]["uploaded_bytes"] == 99
    envelope.use_zone("UTC")


def test_zone_setting_changes_the_offset_and_rejects_unknown_zones():
    envelope.use_zone("Asia/Tokyo")
    assert envelope.as_local("2026-12-03T02:36:56Z") == "2026-12-03T11:36:56+09:00"
    envelope.use_zone("Not/AZone")  # ignored: keeps the current zone
    assert envelope.local_time(0).endswith("+09:00")
    envelope.use_zone("UTC")
    assert envelope.local_time(0) == "1970-01-01T00:00:00+00:00"
    assert validate(cfg(), {"mqtt_envelope_tz": "Europe/London"}, ["/tmp"])["mqtt_envelope_tz"] == "Europe/London"
    with pytest.raises(SettingsError):
        validate(cfg(), {"mqtt_envelope_tz": "Not/AZone"}, ["/tmp"])
    with pytest.raises(SettingsError):
        validate(cfg(), {"mqtt_owner": "<b>x</b>"}, ["/tmp"])


def test_state_payload_survives_missing_sections():
    d = json.loads(envelope.state("1", 0, False, {}, {}, None, None, None))
    assert d["backoff"] is False and d["backoff_until"] is None and d["queue_count"] == 0


@pytest.mark.parametrize("value,ok", [("myhost/immich-bridge", True), ("/a/b/", True), ("", True),
                                      ("a/#", False), ("a b", False), ("a//b", False), ("a/+/b", False)])
def test_root_setting_is_validated(value, ok):
    if ok:
        out = validate(cfg(), {"mqtt_envelope_root": value}, ["/tmp"])
        assert out["mqtt_envelope_root"] == value.strip("/")
    else:
        with pytest.raises(SettingsError):
            validate(cfg(), {"mqtt_envelope_root": value}, ["/tmp"])


def test_envelope_publisher_uses_its_own_connection_and_will():
    broker = Broker()
    pub = MqttPublisher(lambda: f"mqtt://127.0.0.1:{broker.port}", lambda: {"state": envelope.state("1", 0, False, {}, {}, None, None, None)},
                        prefix=lambda: "myhost/immich-bridge/", online=lambda: ("online", envelope.online(True)),
                        will=lambda: ("online", envelope.online(False)), tag="-env")
    pub.start()
    try:
        end = time.time() + 5
        while time.time() < end and not any(t == "myhost/immich-bridge/state" for t, _, _ in broker.got):
            time.sleep(0.05)
        got = {t: (p, r) for t, p, r in broker.got}
        assert json.loads(got["myhost/immich-bridge/online"][0])["online"] is True and got["myhost/immich-bridge/online"][1]
        assert json.loads(got["myhost/immich-bridge/state"][0])["schema_version"] == "1.0.0"
        assert not any(t.startswith("netdocs/") or t.endswith("state/updated") for t in got)  # legacy-only extras
        assert b"immich-bridge-env-" in broker.connect and b"myhost/immich-bridge/online" in broker.connect
        assert b'"online": false' in broker.connect  # the last will
    finally:
        pub.stop()


def test_envelope_publisher_stays_idle_without_a_root():
    broker = Broker()
    pub = MqttPublisher(lambda: f"mqtt://127.0.0.1:{broker.port}", lambda: {"state": "{}"}, prefix=lambda: "", tag="-env")
    pub.start()
    try:
        time.sleep(0.5)
        assert broker.got == [] and broker.connect == b""
    finally:
        pub.stop()


def test_llms_txt_lists_envelope_topics_only_when_on():
    assert "Envelope topics" not in llms_txt(cfg(mqtt_url="mqtt://b:1883"))
    text = llms_txt(cfg(mqtt_url="mqtt://b:1883", mqtt_envelope_root="myhost/immich-bridge"))
    assert "myhost/immich-bridge/online" in text and "myhost/immich-bridge/state" in text
    assert "{{" not in text and "}}" not in text


def test_mqtt_page_lists_topics_and_hides_credentials():
    on = mqtt_page.render("myhost/immich-bridge", "Sam", True, "broker:1883", "abc")
    assert "myhost/immich-bridge/online" in on and "ImmichBridge/state/queue" in on
    assert "overflow-x:auto" in on.replace(" ", "") and "name=viewport" in on
    assert "maximum-scale" not in on and "Changelog" in on and "Owner: Sam" in on
    off = mqtt_page.render("", "", True, "broker:1883", "abc")
    assert "myhost/immich-bridge/online" not in off


def test_mqtt_page_is_served_without_a_token(app):  # noqa: F811
    make, _ = app
    base, _, c, *_ = make()
    c.mqtt_url = "mqtt://user:pw@broker:1883"
    status, body, headers = call(base, "GET", "/mqtt", token=None, raw=True)
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert b"pw" not in body and b"user:" not in body and b"ImmichBridge/" in body


@pytest.mark.parametrize("broker,target", [("192.168.1.50:1883", "http://192.168.1.50/"), ("broker.example:8883", "http://broker.example/"),
                                           ("192.168.1.50:9001", "http://192.168.1.50:9001/"), ("broker", "http://broker/")])
def test_broker_address_is_a_link_to_the_machine(broker, target):
    page = mqtt_page.render("", "", True, broker, "")
    assert f'<a href="{target}">{broker}</a>' in page


def test_page_and_llms_say_when_legacy_goes_and_hide_it_once_retired():
    on = mqtt_page.render("myhost/immich-bridge", "", True, "b:1883", "")
    assert "as soon as nothing reads it" in on and "30 days" not in on and "ImmichBridge/state/queue" in on
    off = mqtt_page.render("myhost/immich-bridge", "", False, "b:1883", "")
    assert "ImmichBridge/state/queue" not in off and "retired" in off and "myhost/immich-bridge/state" in off
    text = llms_txt(cfg(mqtt_url="mqtt://b:1883", mqtt_envelope_root="myhost/immich-bridge"))
    assert "as soon as nothing reads it" in text and "30 days" not in text
    text = llms_txt(cfg(mqtt_url="mqtt://b:1883", mqtt_envelope_root="myhost/immich-bridge", mqtt_legacy=False))
    assert "RETIRED" in text


def test_legacy_switch_is_validated():
    assert validate(cfg(), {"mqtt_legacy": "false"}, ["/tmp"])["mqtt_legacy"] is False
    with pytest.raises(SettingsError):
        validate(cfg(), {"mqtt_legacy": "maybe"}, ["/tmp"])


class ManyBroker(Broker):
    """Like Broker, but takes one connection after another and keeps every CONNECT packet."""

    def _serve(self):
        self.sock.listen(5)
        while True:
            conn, _ = self.sock.accept()
            kind, pkt = self._read(conn)
            self.connect += pkt
            conn.sendall(b"\x20\x02\x00\x00")
            while True:
                kind, body = self._read(conn)
                if kind is None or kind >> 4 == 14:  # closed or DISCONNECT
                    conn.close()
                    break
                if kind >> 4 == 3:
                    tl = int.from_bytes(body[:2], "big")
                    self.got.append((body[2:2 + tl].decode(), body[2 + tl:].decode(), bool(kind & 1)))


def test_retired_tree_is_cleared_from_the_broker_once():
    broker = ManyBroker()
    on = {"v": True}
    pub = MqttPublisher(lambda: f"mqtt://127.0.0.1:{broker.port}", lambda: {"state/queue": "0", "state/autofix": {"applied": 1}},
                        prefix=lambda: "ImmichBridge/" if on["v"] else "", retired=lambda: "" if on["v"] else "ImmichBridge/")
    assert pub.retained_topics() == ["node", "state/autofix", "state/queue", "state/updated"]
    pub.start()
    try:
        end = time.time() + 5
        while time.time() < end and not any(t == "ImmichBridge/state/queue" for t, _, _ in broker.got):
            time.sleep(0.05)
        on["v"] = False  # switched off: the session ends, then one clearing connection with no last will
        end = time.time() + 20
        while time.time() < end and not any(t == "ImmichBridge/state/queue" and p == "" for t, p, _ in broker.got):
            time.sleep(0.1)
        cleared = {t for t, p, r in broker.got if p == "" and r}
        assert cleared == {"ImmichBridge/node", "ImmichBridge/state/autofix", "ImmichBridge/state/queue", "ImmichBridge/state/updated"}
        assert broker.connect.count(b"immich-bridge-clr-") == 1 and b"ImmichBridge/node" not in broker.connect.split(b"immich-bridge-clr-")[1]
    finally:
        pub.stop()


def test_ai_profile_declares_no_llm_calls():
    d = json.loads(envelope.ai_profile())
    assert d["schema_version"] == "1.0.0" and d["calls"] == [] and d["budget_tokens"] == 0 and OFFSET.match(d["timestamp"])
    assert "myhost/immich-bridge/ai/profile" in mqtt_page.render("myhost/immich-bridge", "", True, "b:1883", "")
    assert "myhost/immich-bridge/ai/profile" in llms_txt(cfg(mqtt_url="mqtt://b:1883", mqtt_envelope_root="myhost/immich-bridge"))
