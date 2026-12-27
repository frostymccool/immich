"""The nightly review: kinds of trouble are counted, listed as open / built / skip, and only counts are published."""

import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bridge import envelope, mqtt_page, routines as rt
from bridge.logbuffer import RingLogHandler
from bridge.routines import Routines, autofix_kind, import_kind, next_review

DAY = 24 * 3600
NOW = 1_800_000_000.0


@pytest.fixture
def review(tmp_path):
    r = Routines(str(tmp_path / "routines.db"))
    yield r
    r.close()


def test_a_new_kind_is_open_and_a_built_one_that_comes_back_is_opened_again(review):
    seen = {"import:timeout": 3}
    review.add_source("imports", lambda a, b: list(seen.items()))
    assert review.counts() == {"open": 0, "built": 0, "skip": 0, "reviewed_at": None} and review.payload(str) is None
    assert review.review(NOW) == {"open": 1, "built": 0, "skip": 0, "reviewed_at": NOW}
    review.mark("import:timeout", "built", "retried with a pause, then left for the next sweep")
    seen.clear()
    assert review.review(NOW + DAY)["built"] == 1  # not seen again: stays built
    seen["import:timeout"] = 1
    assert review.review(NOW + 2 * DAY) == {"open": 1, "built": 0, "skip": 0, "reviewed_at": NOW + 2 * DAY}
    (item,) = review.items()
    assert (item["status"], item["reopened"], item["total"], item["last_count"]) == ("open", 1, 4, 1)


def test_not_worth_a_routine_needs_its_reason_and_stays_that_way(review):
    review.add_source("log", lambda a, b: [("log:bridge.pressure:warning", 2), ("links:unreachable", 1)])
    review.review(NOW)
    by = {i["kind"]: i for i in review.items()}
    assert by["log:bridge.pressure:warning"]["status"] == "skip" and "back-off" in by["log:bridge.pressure:warning"]["reason"]
    with pytest.raises(ValueError):
        review.mark("links:unreachable", "skip", " ")
    with pytest.raises(ValueError):
        review.mark("never:seen", "built")
    review.mark("links:unreachable", "skip", "the link's own site was down; it is read again in 6 hours")
    assert review.review(NOW + DAY) == {"open": 0, "built": 0, "skip": 2, "reviewed_at": NOW + DAY}


def test_the_window_is_the_time_since_the_last_review_and_a_broken_source_is_itself_counted(review):
    asked = []
    review.add_source("ok", lambda a, b: asked.append((a, b)) or [("import:other", 0)])  # a zero count is nothing
    review.add_source("off", None)  # a part that is switched off

    def broken(a, b):
        raise RuntimeError("database is locked")

    review.add_source("broken", broken)
    review.review(NOW)
    review.review(NOW + 3600)
    review.review(NOW + 3600 + 5 * DAY)  # the bridge was off for days: two days back at most
    assert asked == [(NOW - DAY, NOW), (NOW, NOW + 3600), (NOW + 3600 + 3 * DAY, NOW + 3600 + 5 * DAY)]
    assert [i["kind"] for i in review.items()] == ["review:source_failed"]


def test_only_counts_are_published(review):
    review.add_source("x", lambda a, b: [("import:timeout", 1), ("autofix:no_place", 9)])
    review.review(NOW)
    envelope.use_zone("America/Los_Angeles")
    out = json.loads(envelope.envelope(**review.payload(envelope.local_time)))
    assert set(out) == {"schema_version", "timestamp", "open", "built", "reviewed_at"}
    assert (out["open"], out["built"]) == (1, 0) and out["reviewed_at"].endswith(("-08:00", "-07:00"))
    assert "myhost/immich-bridge/routines" in mqtt_page.render("myhost/immich-bridge", "", True, "b:1883", "")


def test_errors_become_code_words_never_text():
    assert import_kind("upload failed: HTTP 500: Internal Server Error") == "import:immich_5xx"
    assert import_kind("HTTPConnectionPool(host='x'): Read timed out.") == "import:timeout"
    assert import_kind("Immich says the API key is not valid") == "import:api_key"
    assert import_kind("something about /w/Trips/Summer2026/IMG_0001.JPG") == "import:other"
    assert autofix_kind("could not be checked: HTTP 500") == "autofix:check_failed"
    assert autofix_kind("the camera's clock has no time zone, so its true time is not known") == "autofix:zone_unknown"
    assert autofix_kind("time zone not known yet, so Immich shows this in UTC; no geotagged photo") == "autofix:zone_unknown"
    assert autofix_kind("the file is no longer in the folder") == "autofix:file_moved"
    assert autofix_kind("no geotagged photo within 30 minutes") == "autofix:no_place"


def test_the_log_source_counts_warnings_by_logger_in_the_window():
    ring = RingLogHandler()
    for ts, level, logger in ((NOW - 10, "WARNING", "bridge.worker"), (NOW - 5, "ERROR", "bridge.worker"),
                              (NOW - 5, "INFO", "bridge.worker"), (NOW - 2 * DAY, "WARNING", "bridge.links")):
        ring._buf.append({"id": len(ring._buf) + 1, "ts": ts, "level": level, "logger": logger, "message": "secret path"})
    assert rt.log_source(ring)(NOW - DAY, NOW) == [("log:bridge.worker:error", 1), ("log:bridge.worker:warning", 1)]


def test_the_review_is_at_one_in_the_morning_pacific_also_across_a_clock_change():
    la = ZoneInfo("America/Los_Angeles")
    at = lambda *a: datetime(*a, tzinfo=la).timestamp()  # noqa: E731
    assert next_review(at(2026, 12, 27, 0, 30)) == at(2026, 12, 27, 1, 0)
    assert next_review(at(2026, 12, 27, 1, 0)) == at(2026, 12, 28, 1, 0)
    assert next_review(at(2027, 3, 13, 12, 0)) == at(2027, 3, 14, 1, 0)  # the night the clocks go forward
    assert next_review(at(2027, 3, 14, 12, 0)) == at(2027, 3, 15, 1, 0)


def test_the_first_review_runs_soon_after_the_first_start(review, monkeypatch):
    review.add_source("x", lambda a, b: [("import:timeout", 1)])
    waits = []

    class Stop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return len(waits) > 1  # first wait ends (time to review), the second is the shutdown

    done = []
    review.run(Stop(), lambda: done.append(1))
    assert waits[0] == 60.0 and waits[1] >= 60.0 and done == [1] and review.counts()["open"] == 1


def test_what_the_bridge_records_feeds_the_review(tmp_path):
    from bridge.state import StateStore
    state = StateStore(str(tmp_path / "state.db"))
    state.record_failure("/w/a.jpg", 1, 1.0, None, "upload failed: HTTP 500: boom")
    state.record_failure("/w/b.jpg", 1, 1.0, None, "Read timed out")
    state.record_success("/w/b.jpg", 1, 1.0, "0" * 40, "imported", "asset-1")  # failed, then went through: not a problem
    import time
    got = rt.tally(import_kind(e) for e in state.failed_between(time.time() - 60, time.time() + 1))
    assert got == [("import:immich_5xx", 1)] and state.failed_between(0, 1) == []
    state.close()
