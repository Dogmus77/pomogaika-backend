"""push_notifications.send_push_to_devices with a fake FCM (firebase messaging.send_each
replaced), plus a regression check of send_push_to_all after the refactor."""

import pytest
from firebase_admin import messaging

import push_notifications
from tests.prices_helpers import db  # noqa: F401 (fixture)


class FakeFCM:
    def __init__(self):
        self.batches: list[list] = []
        self.unregistered: set[str] = set()
        self.broken: set[str] = set()

    def send_each(self, msgs, dry_run=False):
        self.batches.append(list(msgs))
        out = []
        for m in msgs:
            if m.token in self.unregistered:
                out.append(messaging.SendResponse(None, messaging.UnregisteredError("gone")))
            elif m.token in self.broken:
                out.append(messaging.SendResponse(None, RuntimeError("quota")))
            else:
                out.append(messaging.SendResponse({"name": f"projects/x/messages/{m.token}"}, None))
        return messaging.BatchResponse(out)


@pytest.fixture
def fcm(monkeypatch):
    fake = FakeFCM()
    monkeypatch.setattr(push_notifications, "_init_firebase", lambda: object())
    monkeypatch.setattr(messaging, "send_each", fake.send_each)
    return fake


def msg(i):
    return {"device_id": f"dev-{i}", "fcm_token": f"tok-{i}", "title": "T", "body": f"B{i}",
            "data": {"type": "price_drop", "wine_id": f"consum_{i}"}}


def test_personal_pushes_are_chunked_and_stale_tokens_cleaned(db, fcm):
    for i in range(620):
        db.rows("device_tokens").append({"device_id": f"dev-{i}", "fcm_token": f"tok-{i}", "platform": "ios"})
    fcm.unregistered = {"tok-3", "tok-555"}
    fcm.broken = {"tok-7"}

    result = push_notifications.send_push_to_devices([msg(i) for i in range(620)])

    assert [len(b) for b in fcm.batches] == [500, 120]
    assert result["sent"] == 617 and result["failed"] == 3 and result["cleaned"] == 2
    assert "dev-3" not in result["delivered"] and "dev-7" not in result["delivered"]
    assert len(result["delivered"]) == 617
    remaining = {r["device_id"] for r in db.rows("device_tokens")}
    assert "dev-3" not in remaining and "dev-555" not in remaining and "dev-7" in remaining

    first = fcm.batches[0][1]
    assert first.token == "tok-1" and first.notification.body == "B1"
    assert first.data == {"type": "price_drop", "wine_id": "consum_1"}
    assert first.android.notification.channel_id == "pomogaika_content"


def test_nothing_to_send_and_firebase_missing(db, monkeypatch):
    assert push_notifications.send_push_to_devices([]) == {"sent": 0, "failed": 0, "cleaned": 0, "delivered": []}
    monkeypatch.setattr(push_notifications, "_init_firebase", lambda: None)
    result = push_notifications.send_push_to_devices([msg(1)])
    assert result["delivered"] == [] and result["failed"] == 1 and "error" in result


def test_send_push_to_all_still_translates_per_device(db, fcm):
    db.rows("device_tokens").extend([
        {"device_id": "a", "fcm_token": "tok-a", "platform": "ios", "language": "ru"},
        {"device_id": "b", "fcm_token": "tok-b", "platform": "android", "language": "en"},
        {"device_id": "c", "fcm_token": "tok-c", "platform": "android", "language": None},
    ])
    fcm.unregistered = {"tok-c"}
    result = push_notifications.send_push_to_all(
        "Новая статья", "Текст", {"type": "article", "article_id": "42"},
        translations={"en": {"title": "New article", "body": "Text"}})
    assert result == {"sent": 2, "failed": 1, "cleaned": 1, "translated": ["en"]}
    titles = {m.token: m.notification.title for m in fcm.batches[0]}
    assert titles == {"tok-a": "Новая статья", "tok-b": "New article", "tok-c": "Новая статья"}
    assert fcm.batches[0][0].data == {"type": "article", "article_id": "42"}
    assert {r["device_id"] for r in db.rows("device_tokens")} == {"a", "b"}
