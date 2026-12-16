"""POST /favorites/sync: validation, full-replace semantics, device settings, prices
from catalog_prices. Fake Supabase; the rate limiter is the real one from ai_routes."""

import pytest
from fastapi.testclient import TestClient

import main
from tests.prices_helpers import db  # noqa: F401 (fixture)

DEVICE = "3F2A-device-0001"


@pytest.fixture
def client():
    return TestClient(main.app)


def body(wines, device=DEVICE, **extra):
    return {"device_id": device, "lang": "ru", "price_alerts": True, "wines": wines, **extra}


def catalog_row(wine_id, price, discount_price=None, discount_percent=None, last_seen="2026-12-17T09:00:00+00:00"):
    eff = discount_price if discount_price is not None else price
    return {"id": wine_id, "store": wine_id.split("_")[0], "name": wine_id, "price": price,
            "discount_price": discount_price, "discount_percent": discount_percent,
            "effective_price": eff, "first_seen_at": "2026-12-01T09:00:00+00:00", "last_seen_at": last_seen}


def favorites(db, device=DEVICE):
    return {r["wine_id"]: r["reference_price"] for r in db.rows("device_favorites") if r["device_id"] == device}


@pytest.fixture
def now_is_dec17(monkeypatch):
    """Freeze 'now' for the 7-day availability window."""
    import prices
    from datetime import datetime, timezone
    real = prices.sync_favorites

    def frozen(req, now=None):
        return real(req, now=datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(prices, "sync_favorites", frozen)


# --- validation -------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    body([], device="1234567"),                                   # device_id < 8
    body([], device="x" * 101),                                   # device_id > 100
    body([], device="   1234567   "),                             # 7 after trimming
    body([{"id": f"consum_{i}", "price_seen": 1} for i in range(301)]),
    body([{"id": "x" * 101, "price_seen": 1}]),
    body([{"id": "   ", "price_seen": 1}]),
    body([{"id": "consum_1", "price_seen": -0.01}]),
    body([{"id": "consum_1", "price_seen": 10000.01}]),
    body([], lang="de"),
    {"device_id": DEVICE, "lang": "ru"},                          # wines is required
])
def test_invalid_requests_are_rejected_without_touching_the_database(client, db, payload):
    r = client.post("/favorites/sync", json=payload)
    assert r.status_code == 422
    assert db.log == []


def test_limits_are_inclusive(client, db):
    wines = [{"id": f"consum_{i}", "price_seen": 10000 if i else 0} for i in range(300)]
    r = client.post("/favorites/sync", json=body(wines, device="12345678", lang="es"))
    assert r.status_code == 200 and len(r.json()["wines"]) == 300
    assert len(favorites(db, "12345678")) == 300


# --- replace semantics ------------------------------------------------------------------

def test_sync_replaces_the_list_and_keeps_existing_reference_prices(client, db, now_is_dec17):
    db.rows("catalog_prices").extend([catalog_row("consum_1", 5.39, 3.99, 26), catalog_row("consum_2", 5.00)])

    r = client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 3.99},
                                                  {"id": "consum_2", "price_seen": 5.00}]))
    assert r.status_code == 200
    assert favorites(db) == {"consum_1": 3.99, "consum_2": 5.00}

    # consum_2 stays with its old reference (price_seen ignored), consum_1 goes, consum_3 comes
    r = client.post("/favorites/sync", json=body([{"id": "consum_2", "price_seen": 9.99},
                                                  {"id": "consum_3", "price_seen": 2.00}]))
    assert r.status_code == 200
    assert favorites(db) == {"consum_2": 5.00, "consum_3": 2.00}
    assert [w["id"] for w in r.json()["wines"]] == ["consum_2", "consum_3"]

    # idempotent
    before = [dict(row) for row in db.rows("device_favorites")]
    client.post("/favorites/sync", json=body([{"id": "consum_2", "price_seen": 1.0},
                                              {"id": "consum_3", "price_seen": 1.0}]))
    assert db.rows("device_favorites") == before

    # empty list clears
    r = client.post("/favorites/sync", json=body([]))
    assert r.status_code == 200 and r.json() == {"wines": []}
    assert favorites(db) == {}


def test_other_devices_are_untouched(client, db):
    client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 3}], device="other-device-1"))
    client.post("/favorites/sync", json=body([{"id": "consum_2", "price_seen": 4}]))
    client.post("/favorites/sync", json=body([]))
    assert favorites(db, "other-device-1") == {"consum_1": 3}


def test_duplicate_ids_count_once_and_first_price_wins(client, db):
    r = client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 3},
                                                  {"id": " consum_1 ", "price_seen": 9}]))
    assert [w["id"] for w in r.json()["wines"]] == ["consum_1"]
    assert favorites(db) == {"consum_1": 3}


def test_missing_price_seen_takes_the_catalogue_price(client, db):
    db.rows("catalog_prices").append(catalog_row("consum_1", 5.39, 3.99))
    client.post("/favorites/sync", json=body([{"id": "consum_1"}, {"id": "consum_404"}]))
    assert favorites(db) == {"consum_1": 3.99, "consum_404": None}


# --- response -----------------------------------------------------------------------------

def test_prices_and_availability_come_from_catalog_prices(client, db, now_is_dec17):
    db.rows("catalog_prices").extend([
        catalog_row("consum_12739", 5.39, 3.99, 26, last_seen="2026-12-17T09:00:00.123456+00:00"),
        catalog_row("mercadona_5", 2.5, last_seen="2026-12-10T12:30:00+00:00"),   # 6 days 23.5 h
        catalog_row("masymas_7", 4.0, last_seen="2026-12-10T11:59:00+00:00"),     # just over 7 days
    ])
    r = client.post("/favorites/sync", json=body([
        {"id": "consum_12739", "price_seen": 3.99}, {"id": "mercadona_5", "price_seen": 2.5},
        {"id": "masymas_7", "price_seen": 4.0}, {"id": "dia_123", "price_seen": 1.2}]))
    assert r.status_code == 200
    assert r.json() == {"wines": [
        {"id": "consum_12739", "available": True, "price": 5.39, "discount_price": 3.99,
         "discount_percent": 26, "checked_at": "2026-12-17T09:00:00Z"},
        {"id": "mercadona_5", "available": True, "price": 2.5, "discount_price": None,
         "discount_percent": None, "checked_at": "2026-12-10T12:30:00Z"},
        {"id": "masymas_7", "available": False, "price": None, "discount_price": None,
         "discount_percent": None, "checked_at": None},
        {"id": "dia_123", "available": False, "price": None, "discount_price": None,
         "discount_percent": None, "checked_at": None},
    ]}


# --- device settings ------------------------------------------------------------------------

def test_language_and_toggle_update_an_existing_token_row(client, db):
    db.rows("device_tokens").append({"device_id": DEVICE, "fcm_token": "t", "platform": "ios",
                                     "language": "ru", "price_alerts": True})
    client.post("/favorites/sync", json=body([], lang="be", price_alerts=False))
    assert db.rows("device_tokens")[0]["language"] == "be"
    assert db.rows("device_tokens")[0]["price_alerts"] is False

    client.post("/favorites/sync", json={"device_id": DEVICE, "wines": []})   # absent: left as is
    assert db.rows("device_tokens")[0]["language"] == "be"
    assert db.rows("device_tokens")[0]["price_alerts"] is False


def test_no_token_row_is_created_by_sync(client, db):
    client.post("/favorites/sync", json=body([], lang="en"))
    assert db.rows("device_tokens") == []


def test_failed_settings_update_does_not_fail_the_sync(client, db):
    db.fail_on("device_tokens", "update")             # e.g. migration not applied yet
    r = client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 2}]))
    assert r.status_code == 200 and favorites(db) == {"consum_1": 2}


# --- failures and limits ------------------------------------------------------------------

def test_supabase_failure_is_retried_once_then_502(client, db):
    db.fail_on("catalog_prices", "select")
    r = client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 2}]))
    assert r.status_code == 200 and favorites(db) == {"consum_1": 2}

    db.fail_on("catalog_prices", "select", times=2)
    r = client.post("/favorites/sync", json=body([{"id": "consum_1", "price_seen": 2}]))
    assert r.status_code == 502 and "detail" in r.json()


def test_rate_limit_per_ip(client, db):
    for _ in range(30):
        assert client.post("/favorites/sync", json=body([])).status_code == 200
    r = client.post("/favorites/sync", json=body([]))
    assert r.status_code == 429
    other_ip = client.post("/favorites/sync", json=body([]), headers={"x-forwarded-for": "10.0.0.2"})
    assert other_ip.status_code == 200
