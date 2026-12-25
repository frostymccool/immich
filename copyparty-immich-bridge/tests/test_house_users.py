import json
import threading

import pytest

from bridge import house_users
from bridge.mqtt import _take_packet, publish_packet


class Answer:
    def __init__(self, users, status=200):
        self.status_code, self._users = status, users

    def json(self):
        return {"users": self._users}


def user(uid, email, enabled=True, groups=("home_sites",)):
    return {"id": uid, "name": uid.title(), "email": email, "enabled": enabled, "groups": list(groups)}


@pytest.fixture
def house(tmp_path, monkeypatch):
    (tmp_path / "house.token").write_text("t\n")
    answer = {"now": Answer([])}
    monkeypatch.setattr(house_users.requests, "get", lambda *a, **k: answer["now"])
    emails = {"main": "Owner@example.test", "sam": "sam@example.test"}
    h = house_users.HouseUsers(str(tmp_path / "house.json"), str(tmp_path / "house.token"),
                               lambda: "https://login.example.test/api", lambda: "home_sites", lambda: emails)
    return h, answer, emails, tmp_path


def test_people_are_linked_by_email_and_switched_off_but_never_forgotten(house):
    h, answer, emails, tmp = house
    answer["now"] = Answer([user("h1", "owner@example.test"), user("h2", "sam@example.test"), user("h3", "new@example.test")])
    assert h.sync()
    assert h.person("OWNER@example.test") == "main" and not h.off("sam")
    assert h.describe()["waiting"] == [{"name": "H3", "email": "new@example.test"}]
    # disabled, gone, and an address changed: the link is by id from now on
    answer["now"] = Answer([user("h1", "other@example.test"), user("h2", "sam@example.test", enabled=False)])
    assert h.sync()
    assert h.person("other@example.test") == "main" and h.off("sam") and h.person("sam@example.test") is None
    assert h.describe()["off"] == ["sam"] and h.describe()["waiting"] == []
    saved = json.loads((tmp / "house.json").read_text())["people"]
    assert saved["h2"]["uid"] == "sam" and saved["h3"]["allowed"] is False
    again = house_users.HouseUsers(str(tmp / "house.json"), str(tmp / "house.token"), lambda: "https://x", lambda: "home_sites", lambda: emails)
    assert again.off("sam")


def test_no_usable_answer_changes_nothing(house):
    h, answer, _, _ = house
    answer["now"] = Answer([user("h2", "sam@example.test")])
    assert h.sync()
    for bad in (Answer([]), Answer([user("h2", "sam@example.test", enabled=False)], status=500)):
        answer["now"] = bad
        assert not h.sync() and not h.off("sam")


def test_without_a_token_it_is_off(tmp_path):
    h = house_users.HouseUsers(str(tmp_path / "h.json"), str(tmp_path / "none"), lambda: "https://x", lambda: "", lambda: {})
    assert not h.active() and not h.sync() and not h.off("main")


def test_packets_are_split_from_the_stream():
    one = publish_packet("a/b", "x" * 200, False)
    assert _take_packet(one[:5]) == (None, one[:5])
    assert _take_packet(one + one) == (one, one)
