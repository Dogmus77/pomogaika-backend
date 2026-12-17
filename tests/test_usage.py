"""Usage analytics (usage.py): User-Agent parsing, the daily visitor salt, what each
endpoint logs (through the real app and middleware), the batch writer with Supabase
down or the table missing, text retention, and the admin aggregation. Fake Supabase,
fake Claude: no network."""

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import ai_routes
import main
import usage
from auth import require_admin
from tests.fake_supabase import FakeAPIError, FakeSupabase
from tests.prices_helpers import catalogue, wine  # noqa: F401 (fixture)
from tests.test_scan import image_b64

IOS_UA = "Pomogaika/15 CFNetwork/3826.500.111.2.2 Darwin/25.0.0"
ANDROID_UA = "okhttp/4.12.0"
WEB_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15"
IP = "83.45.12.200"


# --- fixtures ---------------------------------------------------------------------------

@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setattr(usage, "get_supabase", lambda: fake)
    monkeypatch.setattr(usage, "reset_supabase", lambda: None)
    reset_usage_state(monkeypatch)
    return fake


def reset_usage_state(monkeypatch):
    usage._queue.clear()
    usage._last_warned.clear()
    for name, value in (("_salt", None), ("_retry_at", 0.0), ("_backoff", 0.0), ("_dropped", 0),
                        ("_retention_day", None), ("_salt_retry_at", 0.0), ("_wake", None)):
        monkeypatch.setattr(usage, name, value)
    ai_routes._hits.clear()
    ai_routes._scan_daily.clear()
    ai_routes._pairings_cache.clear()


@pytest.fixture
def app_client(db, monkeypatch, catalogue):  # noqa: F811 (fixture)
    wines = [wine("consum_1", 8.0, wine_type="tinto", name="Vino Rioja Crianza"),
             wine("mercadona_2", 5.0, 4.0, wine_type="tinto", name="Vino Ribera Roble"),
             wine("masymas_3", 6.0, wine_type="blanco", name="Albariño Rías Baixas")]
    monkeypatch.setitem(main.wine_cache, "wines", wines)
    monkeypatch.setitem(main.wine_cache, "last_update", time.time())
    main.cache_ready.set()
    catalogue.set(wines)
    replies = {}

    async def fake_structured_json(*, label, **_):
        return replies.get(label.split(" ")[0])
    monkeypatch.setattr(ai_routes, "structured_json", fake_structured_json)
    client = TestClient(main.app)
    client.replies = replies
    yield client
    app = main.app
    app.dependency_overrides.pop(require_admin, None)


def flush():
    return asyncio.run(usage.flush())


def events():
    return list(usage._queue)


# --- User-Agent, visitor --------------------------------------------------------------

@pytest.mark.parametrize("ua, expected", [
    (IOS_UA, ("ios", "15")),
    ("%D0%9F%D0%BE%D0%BC%D0%BE%D0%B3%D0%B0%D0%B9%D0%BA%D0%B0/12 CFNetwork/1568.100.1 Darwin/24.0.0", ("ios", "12")),
    ("Pomogaika/2.4.0.15 CFNetwork/3826 Darwin/25.0.0", ("ios", "2.4.0.15")),
    ("CFNetwork/1568.100.1 Darwin/24.0.0", ("ios", None)),            # no app product: no build
    ("Pomogaika/abc CFNetwork/1 Darwin/25", ("ios", None)),
    ("okhttp/4.12.0", ("android", None)),
    ("OkHttp/5.0", ("android", None)),
    (WEB_UA, ("web", None)),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148", ("web", None)),
    ("curl/8.7.1", ("other", None)),
    ("python-requests/2.32", ("other", None)),
    ("", ("other", None)),
    (None, ("other", None)),
])
def test_parse_user_agent(ua, expected):
    assert usage.parse_user_agent(ua) == expected


def test_visitor_hash():
    salt = bytes(32)
    h = usage.visitor_hash(salt, IP, IOS_UA)
    assert len(h) == 16 and int(h, 16) >= 0
    assert h == usage.visitor_hash(salt, IP, IOS_UA)
    assert h != usage.visitor_hash(b"\x01" * 32, IP, IOS_UA)          # tomorrow's salt
    assert h != usage.visitor_hash(salt, "83.45.12.201", IOS_UA)
    assert h != usage.visitor_hash(salt, IP, ANDROID_UA)
    assert IP not in h


# --- daily salt -------------------------------------------------------------------------

def salt_row(db):
    rows = [r for r in db.rows("app_state") if r["key"] == usage.SALT_KEY]
    return rows[0]["value"] if rows else None


def test_salt_is_created_kept_for_the_day_and_replaced_the_next_day(db, monkeypatch):
    day1, day2 = date(2026, 12, 17), date(2026, 12, 18)
    s1 = usage.ensure_salt(day1)
    assert s1.persisted and len(s1.key) == 32
    assert salt_row(db) == {"date": "2026-12-17", "salt": s1.key.hex()}

    # a restart the same day keeps the stored salt
    monkeypatch.setattr(usage, "_salt", None)
    assert usage.ensure_salt(day1).key == s1.key

    # the next day: a new salt replaces yesterday's, which is gone from the database
    s2 = usage.ensure_salt(day2)
    assert s2.key != s1.key
    assert salt_row(db) == {"date": "2026-12-18", "salt": s2.key.hex()}
    assert s1.key.hex() not in json.dumps(db.rows("app_state"))


def test_salt_race_two_processes_agree(db, monkeypatch):
    day = date(2026, 12, 17)
    db.tables["app_state"].append({"key": usage.SALT_KEY, "value": {"date": "2026-12-16", "salt": "aa" * 32}})

    # another process rotates between our read and our compare-and-set
    other = {"date": "2026-12-17", "salt": "bb" * 32}

    def other_process_wins(fake):
        for r in fake.rows("app_state"):
            if r["key"] == usage.SALT_KEY and r["value"]["date"] == "2026-12-16":
                r["value"] = dict(other)
    db.hooks[("app_state", "update")] = other_process_wins
    assert usage.ensure_salt(day).key == bytes.fromhex("bb" * 32)
    assert salt_row(db) == other


def test_salt_falls_back_to_local_and_is_persisted_later(db):
    day = date(2026, 12, 17)
    db.fail_on("app_state", "select", times=1)
    local = usage.ensure_salt(day)
    assert not local.persisted and salt_row(db) is None
    stored = usage.ensure_salt(day)          # Supabase is back: the same salt is stored
    assert stored.persisted and stored.key == local.key
    assert salt_row(db)["salt"] == local.key.hex()


# --- what the endpoints log ---------------------------------------------------------------

def test_recommend_logs_choices_and_result_count(app_client):
    r = app_client.get("/recommend?dish=meat&cooking_method=grilled&meal_time=dinner&cuisine=spanish"
                       "&min_price=2&max_price=15&lang=es&stores=consum,mercadona,dia",
                       headers={"User-Agent": IOS_UA, "X-Forwarded-For": f"{IP}, 10.0.0.1"})
    assert r.status_code == 200
    [e] = events()
    assert e["kind"] == "recommend" and e["platform"] == "ios" and e["app_build"] == "15"
    assert e["lang"] == "es" and e["status"] == 200 and e["latency_ms"] >= 0
    assert e["params"] == {"dish": "meat", "cooking_method": "grilled", "meal_time": "dinner",
                           "cuisine": "spanish", "min_price": 2, "max_price": 15,
                           "stores": ["consum", "mercadona", "dia"], "total": r.json()["total"]}
    assert e["result_count"] == len(r.json()["wines"]) and e["text"] is None
    assert e["device_id"] is None


def test_search_logs_query_as_text(app_client):
    r = app_client.get("/search?query=ALBARI%C3%91O&wine_type=blanco&stores=masymas",
                       headers={"User-Agent": ANDROID_UA})
    assert r.status_code == 200 and r.json()["total"] == 1
    [e] = events()
    assert (e["kind"], e["platform"], e["app_build"]) == ("search", "android", None)
    assert e["text"] == "albariño" and e["result_count"] == 1
    assert e["params"] == {"wine_type": "blanco", "stores": ["masymas"], "total": 1, "flow": "search"}

    app_client.get("/search?query=%20Rioja%20%20", headers={"User-Agent": ANDROID_UA})
    assert events()[-1]["text"] == "rioja"
    app_client.get("/search?wine_type=tinto&min_price=0.0&max_price=500.0",
                   headers={"User-Agent": ANDROID_UA})                            # type chip
    assert events()[-1]["text"] is None and events()[-1]["params"]["flow"] == "search"


def test_party_flow_searches_are_marked_and_keep_no_text(app_client):
    # the party flow sends the quiz budget (min >= 2 €) and, for semi-sweet, app-made queries
    app_client.get("/search?query=semidulce&min_price=2.0&max_price=15.0", headers={"User-Agent": IOS_UA})
    app_client.get("/search?wine_type=cava&min_price=5&max_price=20", headers={"User-Agent": IOS_UA})
    semi, cava = events()
    assert semi["text"] is None and semi["params"]["flow"] == "party"
    assert semi["params"]["party_query"] == "semidulce" and semi["params"]["min_price"] == 2.0
    assert cava["text"] is None and cava["params"] == {
        "wine_type": "cava", "min_price": 5, "max_price": 20, "flow": "party", "total": 0}


def test_deals_and_errors_are_logged(app_client):
    assert app_client.get("/deals?lang=ru&offset=0&limit=40&wine_type=tinto",
                          headers={"User-Agent": ANDROID_UA}).status_code == 200
    assert app_client.get("/recommend?dish=fish&stores=nope", headers={"User-Agent": IOS_UA}).status_code == 422
    assert app_client.get("/recommend", headers={"User-Agent": IOS_UA}).status_code == 422
    deals, bad_store, no_dish = events()
    assert deals["kind"] == "deals" and deals["result_count"] == 1
    assert deals["params"] == {"wine_type": "tinto", "offset": 0, "limit": 40, "total": 1}
    assert bad_store["status"] == 422 and bad_store["params"]["stores"] == ["nope"]
    assert no_dish["status"] == 422 and no_dish["result_count"] is None


def test_ask_logs_text_and_what_the_model_understood(app_client):
    app_client.replies["Ask"] = {
        "understood": True, "mode": "pairing", "meal_time": "dinner", "dishes": ["fish"],
        "cooking_method": "grilled", "cuisine": "spanish", "min_price": None, "max_price": 10,
        "party_wine_preference": None, "party_occasion": None}
    r = app_client.post("/ask", json={"text": "Рыба на гриле, до 10 евро", "lang": "ru"},
                        headers={"User-Agent": IOS_UA})
    assert r.status_code == 200
    [e] = events()
    assert e["kind"] == "ask" and e["lang"] == "ru" and e["text"] == "Рыба на гриле, до 10 евро"
    assert e["params"]["understood"] is True and e["params"]["mode"] == "pairing"
    assert e["params"]["dishes"] == ["fish"] and e["params"]["max_price"] == 10

    app_client.replies["Ask"] = None                      # the model failed -> 502
    assert app_client.post("/ask", json={"text": "вино", "lang": "en"},
                           headers={"User-Agent": IOS_UA}).status_code == 502
    failed = events()[-1]
    assert failed["status"] == 502 and failed["text"] == "вино" and "understood" not in failed["params"]


def test_ask_rate_limit_is_logged_as_429(app_client):
    app_client.replies["Ask"] = {"understood": False, "mode": "pairing", "meal_time": None, "dishes": [],
                                 "cooking_method": None, "cuisine": None, "min_price": None,
                                 "max_price": None, "party_wine_preference": None, "party_occasion": None}
    for _ in range(11):
        r = app_client.post("/ask", json={"text": "hola", "lang": "es"}, headers={"User-Agent": ANDROID_UA})
    assert r.status_code == 429
    assert [e["status"] for e in events()] == [200] * 10 + [429]
    assert events()[0]["params"] == {"understood": False, "mode": None}


def test_scan_logs_outcome_never_the_image_or_device_id(app_client):
    app_client.replies["Scan"] = {
        "is_wine": True, "readable": True, "producer": "Rioja", "name": "Crianza", "wine_type": "tinto",
        "region": "Rioja", "grape": None, "vintage": None, "summary": "Tinto.", "search_terms": ["Rioja Crianza"]}
    image = image_b64()
    r = app_client.post("/scan", json={"device_id": "device-secret-1", "lang": "uk", "stores": ["consum"],
                                       "image": image}, headers={"User-Agent": IOS_UA})
    assert r.status_code == 200
    [e] = events()
    assert e["kind"] == "scan" and e["lang"] == "uk" and e["device_id"] is None
    assert e["params"]["recognized"] is True and e["params"]["stores"] == ["consum"]
    assert e["params"]["matched"] == len(r.json()["matches"]) == e["result_count"]
    assert e["params"]["quota_left"] == ai_routes.SCAN_PER_DEVICE_PER_DAY - 1
    dumped = json.dumps(usage._row(e), ensure_ascii=False)
    assert image[:100] not in dumped and "device-secret-1" not in dumped

    assert app_client.post("/scan", content=b"x" * (ai_routes.SCAN_MAX_BODY + 1),
                           headers={"User-Agent": IOS_UA, "Content-Type": "application/json"}).status_code == 413
    assert events()[-1]["status"] == 413


def test_pairings_logs_wine_and_cache(app_client):
    app_client.replies["Pairings"] = {"dishes": [{"dish": "Cordero", "why": "Taninos."},
                                                 {"dish": "Queso", "why": "Grasa."}]}
    body = {"wine_id": "consum_1", "name": "Vino Rioja Crianza", "lang": "es"}
    assert app_client.post("/pairings", json=body, headers={"User-Agent": ANDROID_UA}).status_code == 200
    assert app_client.post("/pairings", json=body, headers={"User-Agent": ANDROID_UA}).status_code == 200
    first, second = events()
    assert first["params"] == {"wine_id": "consum_1", "cached": False} and first["result_count"] == 2
    assert second["params"] == {"wine_id": "consum_1", "cached": True} and second["result_count"] == 2


def test_web_and_other_endpoints_are_not_logged(app_client):
    app_client.get("/recommend?dish=fish", headers={"User-Agent": WEB_UA})
    app_client.get("/search?query=rioja", headers={"User-Agent": WEB_UA})
    app_client.get("/health", headers={"User-Agent": IOS_UA})
    app_client.get("/version", headers={"User-Agent": IOS_UA})
    app_client.get("/stores", headers={"User-Agent": ANDROID_UA})
    assert events() == []
    app_client.get("/search?query=rioja", headers={"User-Agent": "curl/8.7.1"})
    assert [e["platform"] for e in events()] == ["other"]


def test_phase2_headers(app_client):
    app_client.get("/search?query=x", headers={"User-Agent": ANDROID_UA, "X-Device-Id": "dev-42",
                                               "X-App-Version": "2.5.0"})
    [e] = events()
    assert e["device_id"] is None and e["app_build"] == "2.5.0"  # X-Device-Id ignored until phase 2


# --- writer --------------------------------------------------------------------------------

def test_flush_writes_rows_with_a_visitor_and_no_ip(app_client, db):
    app_client.get("/search?query=rioja", headers={"User-Agent": IOS_UA, "X-Forwarded-For": IP})
    app_client.get("/search?query=cava", headers={"User-Agent": IOS_UA, "X-Forwarded-For": IP})
    app_client.get("/search?query=cava", headers={"User-Agent": ANDROID_UA, "X-Forwarded-For": IP})
    assert flush() == 3 and not usage._queue
    rows = db.rows("usage_events")
    assert [r["text"] for r in rows] == ["rioja", "cava", "cava"]
    assert rows[0]["visitor"] == rows[1]["visitor"] != rows[2]["visitor"]
    assert all(len(r["visitor"]) == 16 for r in rows)
    assert IP not in json.dumps(rows) and not any(k.startswith("_") for r in rows for k in r)
    assert salt_row(db)["date"] == usage.madrid_today().isoformat()

    # once the salt is in memory, the hash is taken at request time
    app_client.get("/search?query=x", headers={"User-Agent": IOS_UA, "X-Forwarded-For": IP})
    assert "_src" not in events()[0] and events()[0]["visitor"] == rows[0]["visitor"]


def test_supabase_down_never_breaks_requests(app_client, db, monkeypatch, caplog):
    def unreachable():
        raise ConnectionError("Supabase unreachable")
    monkeypatch.setattr(usage, "get_supabase", unreachable)
    for _ in range(3):
        assert app_client.get("/search?query=rioja", headers={"User-Agent": IOS_UA}).status_code == 200
    with caplog.at_level(logging.WARNING, logger="usage"):
        assert flush() == 0                  # no exception
        assert len(usage._queue) == 3        # kept for the next try
        assert usage._retry_at > time.monotonic()
        usage._retry_at = 0.0
        assert flush() == 0
    write_warnings = [r for r in caplog.records if "not written" in r.getMessage()]
    assert len(write_warnings) == 1          # rate-limited

    monkeypatch.setattr(usage, "get_supabase", lambda: db)
    usage._retry_at = 0.0
    assert flush() == 3 and len(db.rows("usage_events")) == 3


def test_missing_table_keeps_api_working(app_client, db):
    from postgrest.exceptions import APIError
    db.fail_on("usage_events", "insert", times=2, exc=APIError({
        "message": "Could not find the table 'public.usage_events' in the schema cache", "code": "PGRST205"}))
    assert app_client.get("/search?query=rioja", headers={"User-Agent": IOS_UA}).status_code == 200
    assert flush() == 0 and len(usage._queue) == 1


def test_queue_is_bounded(db, monkeypatch):
    monkeypatch.setattr(usage, "QUEUE_MAX", 5)
    for i in range(8):
        info = usage.start_event("search", {"type": "http", "method": "GET", "path": "/search",
                                            "headers": [(b"user-agent", IOS_UA.encode())],
                                            "query_string": f"query=q{i}".encode(), "client": ("1.2.3.4", 1)})
        usage.finish_event(info, 200)
    assert [e["text"] for e in usage._queue] == ["q3", "q4", "q5", "q6", "q7"]


def test_partial_write_requeues_only_the_rest(db, monkeypatch):
    monkeypatch.setattr(usage, "INSERT_CHUNK", 2)
    for i in range(5):
        info = usage.start_event("search", {"type": "http", "method": "GET", "path": "/search",
                                            "headers": [(b"user-agent", ANDROID_UA.encode())],
                                            "query_string": f"query=q{i}".encode(), "client": ("1.2.3.4", 1)})
        usage.finish_event(info, 200)
    calls = {"n": 0}

    def second_insert_fails(_):
        calls["n"] += 1
        if calls["n"] == 2:
            raise FakeAPIError("boom")
    db.hooks[("usage_events", "insert")] = second_insert_fails
    assert flush() == 2
    assert [e["text"] for e in usage._queue] == ["q2", "q3", "q4"]


def test_purge_old_texts(db):
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    for days_ago, text in ((120, "old"), (91, "old too"), (89, "kept"), (1, "new"), (200, None)):
        db.tables["usage_events"].append({"id": days_ago, "ts": (now - timedelta(days=days_ago)).isoformat(),
                                          "kind": "search", "text": text})
    usage.purge_old_texts(now)
    assert {r["id"]: r["text"] for r in db.rows("usage_events")} == \
        {120: None, 91: None, 89: "kept", 1: "new", 200: None}
    assert len(db.rows("usage_events")) == 5         # rows stay


# --- aggregation ---------------------------------------------------------------------------

def ev(ts, kind, platform="ios", visitor="v1", status=200, params=None, text=None, result_count=None,
       lang="ru", app_build=None):
    return {"ts": ts, "kind": kind, "platform": platform, "visitor": visitor, "status": status,
            "params": params or {}, "text": text, "result_count": result_count, "lang": lang,
            "app_build": app_build}


@pytest.mark.parametrize("value, bucket", [
    (2, "2-6"), (6, "2-6"), (6.01, "6-15"), (15, "6-15"), (15.5, "15-30"), (30, "15-30"),
    (30.01, "30+"), (50, "30+"), (None, None), ("15", None), (True, None),
])
def test_budget_bucket(value, bucket):
    assert usage.budget_bucket(value) == bucket


def test_aggregate():
    today = date(2026, 12, 17)
    rows = [
        # 23:30 UTC on the 16th is 00:30 on the 17th in Madrid
        ev("2026-12-16T23:30:00+00:00", "recommend", visitor="a", app_build="15",
           params={"dish": "fish,meat", "cooking_method": "grilled", "meal_time": "dinner",
                   "cuisine": "spanish", "max_price": 15, "stores": ["consum", "mercadona"]}, result_count=10),
        ev("2026-12-17T10:00:00+00:00", "recommend", visitor="a", app_build="15",
           params={"dish": "fish", "max_price": 50, "stores": ["consum"]}, result_count=0),
        ev("2026-12-17T10:05:00+00:00", "recommend", visitor="b", app_build="12", params={"dish": "cheese"},
           result_count=3, lang="es"),
        ev("2026-12-16T22:59:00+00:00", "search", platform="android", visitor="c", text="rioja", result_count=4),
        ev("2026-12-17T11:00:00+00:00", "search", platform="android", visitor="c", text="albariño",
           result_count=0, params={"wine_type": "blanco"}),
        ev("2026-12-17T11:01:00+00:00", "search", platform="android", visitor="c", text="albariño", result_count=0),
        ev("2026-12-17T11:02:00+00:00", "search", platform="android", visitor="c", params={"wine_type": "tinto"},
           result_count=40),
        ev("2026-12-17T12:00:00+00:00", "ask", visitor="a", params={"understood": True, "mode": "pairing"}),
        ev("2026-12-17T12:01:00+00:00", "ask", visitor="a", params={"understood": True, "mode": "party"}),
        ev("2026-12-17T12:02:00+00:00", "ask", visitor="a", params={"understood": False}),
        ev("2026-12-17T12:03:00+00:00", "ask", visitor="a", status=502),
        ev("2026-12-17T12:04:00+00:00", "ask", visitor="a", status=429),
        ev("2026-12-17T13:00:00+00:00", "scan", visitor="b", params={"recognized": True, "matched": 2}),
        ev("2026-12-17T13:01:00+00:00", "scan", visitor="b", params={"recognized": True, "matched": 0}),
        ev("2026-12-17T13:02:00+00:00", "scan", visitor="b", params={"recognized": False}),
        ev("2026-12-17T14:00:00+00:00", "deals", platform="android", visitor="d", params={"offset": 0}),
        ev("2026-12-17T14:01:00+00:00", "deals", platform="android", visitor="d", params={"offset": 40}),
        ev("2026-12-17T14:02:00+00:00", "deals", platform="android", visitor="d",
           params={"offset": 0, "wine_type": "cava"}),
        ev("2026-12-17T15:00:00+00:00", "pairings", visitor="a", params={"cached": True}),
        ev("2026-12-17T15:01:00+00:00", "pairings", visitor="a", params={"cached": False}),
        # party flow: counted apart, not as searches
        ev("2026-12-17T11:10:00+00:00", "search", platform="android", visitor="c",
           params={"flow": "party", "wine_type": "tinto", "min_price": 2}),
        ev("2026-12-17T11:10:00+00:00", "search", platform="android", visitor="c",
           params={"flow": "party", "party_query": "semidulce", "min_price": 2}),
        # other: counted as a daily visitor only
        ev("2026-12-17T16:00:00+00:00", "search", platform="other", visitor="bot", text="spam", result_count=0),
        # web (never logged, but ignored if present) and out-of-range rows
        ev("2026-12-17T16:00:00+00:00", "search", platform="web", visitor="w", text="web"),
        ev("2026-12-10T10:00:00+00:00", "search", visitor="old", text="old"),
    ]
    out = usage.aggregate(rows, today=today, days=2, devices={"x": 1}, collecting_since=date(2026, 12, 16))
    assert out["range"] == {"from": "2026-12-16", "to": "2026-12-17", "days": 2, "tz": "Europe/Madrid"}
    assert out["collecting_since"] == "2026-12-16"
    d16, d17 = out["daily"]
    assert d16 == {"date": "2026-12-16", "visitors": {"ios": 0, "android": 1, "other": 0},
                   "events": {"recommend": 0, "search": 1, "ask": 0, "scan": 0, "deals": 0, "pairings": 0}}
    assert d17["visitors"] == {"ios": 2, "android": 2, "other": 1}
    assert d17["events"] == {"recommend": 3, "search": 3, "ask": 3, "scan": 3, "deals": 3, "pairings": 2}
    assert out["totals"]["events"] == {"recommend": 3, "search": 4, "ask": 3, "scan": 3, "deals": 3, "pairings": 2}
    assert out["totals"]["avg_daily_visitors"] == {"ios": 0.0, "android": 1.0, "other": 0.0}  # complete days only
    assert out["totals"]["avg_days"] == 1
    assert out["errors"]["by_kind"]["ask"] == 2 and out["errors"]["by_status"] == {"429": 1, "502": 1}
    assert out["devices"] == {"x": 1}

    rec = out["recommend"]
    assert rec["dish"] == [["fish", 2], ["cheese", 1], ["meat", 1]]
    assert rec["cooking_method"] == [["grilled", 1]] and rec["meal_time"] == [["dinner", 1]]
    assert rec["cuisine"] == [["spanish", 1]]
    assert rec["budget"] == [["2-6", 0], ["6-15", 1], ["15-30", 0], ["30+", 1]]
    assert rec["stores"] == [["consum", 2], ["mercadona", 1]]
    assert rec["zero_results"] == 1
    assert out["lang"][0] == ["ru", 17] and ["es", 1] in out["lang"]
    assert out["app_builds"] == {"ios": [["12", 1], ["15", 1]], "android": []}   # visitor-days

    assert out["search"]["top"] == [["albariño", 2], ["rioja", 1]]
    assert out["search"]["zero_results"] == [["albariño", 2]]
    assert out["search"]["total"] == 4 and out["search"]["with_text"] == 3
    assert out["search"]["wine_type"] == [["blanco", 1], ["tinto", 1]]
    assert out["ask"] == {"total": 3, "understood": 2, "modes": [["pairing", 1], ["party", 1]]}
    assert out["scan"] == {"total": 3, "recognized": 2, "matched": 1}
    assert out["deals"] == {"views": 2, "pages": 3, "wine_type": [["all", 1], ["cava", 1]]}
    assert out["pairings"] == {"total": 2, "cached": 1}
    assert out["party"] == {"requests": 2, "filters": [["semidulce", 1], ["tinto", 1]]}


def test_aggregate_empty_and_first_day():
    today = date(2026, 12, 17)
    empty = usage.aggregate([], today=today, days=7)
    assert len(empty["daily"]) == 7 and empty["daily"][0]["date"] == "2026-12-11"
    assert empty["collecting_since"] is None and empty["totals"]["avg_days"] == 0
    assert empty["totals"]["avg_daily_visitors"] == {"ios": 0.0, "android": 0.0, "other": 0.0}
    assert empty["recommend"]["budget"] == [["2-6", 0], ["6-15", 0], ["15-30", 0], ["30+", 0]]
    # collection started today: the average is today's number
    first = usage.aggregate([ev("2026-12-17T10:00:00+00:00", "search", visitor="x")], today=today, days=7,
                            collecting_since=today)
    assert first["totals"]["avg_daily_visitors"]["ios"] == 1.0 and first["totals"]["avg_days"] == 1


def test_top_lists_are_capped():
    rows = [ev("2026-12-17T10:00:00+00:00", "search", text=f"q{i:02d}") for i in range(40)]
    out = usage.aggregate(rows, today=date(2026, 12, 17), days=1)
    assert len(out["search"]["top"]) == 30


# --- admin endpoints -------------------------------------------------------------------------

@pytest.fixture
def admin(app_client):
    main.app.dependency_overrides[require_admin] = lambda: object()
    return app_client


def test_admin_requires_auth(app_client):
    assert app_client.get("/admin/analytics").status_code in (401, 422)
    assert app_client.get("/admin/analytics/texts?kind=ask").status_code in (401, 422)


def test_admin_analytics(admin, db):
    now = datetime.now(timezone.utc)
    db.tables["usage_events"] += [
        {"id": 1, **ev(now.isoformat(), "search", text="rioja", result_count=0)},
        {"id": 2, **ev((now - timedelta(days=40)).isoformat(), "search", text="old")},
    ]
    db.tables["device_tokens"] += [
        {"device_id": "a", "platform": "ios", "updated_at": now.isoformat()},
        {"device_id": "b", "platform": "android", "updated_at": (now - timedelta(days=3)).isoformat()},
        {"device_id": "c", "platform": "android", "updated_at": (now - timedelta(days=60)).isoformat()},
    ]
    db.tables["device_favorites"] += [{"device_id": "a", "wine_id": "w1"}, {"device_id": "a", "wine_id": "w2"},
                                      {"device_id": "b", "wine_id": "w1"}]
    r = admin.get("/admin/analytics?days=30")
    assert r.status_code == 200
    body = r.json()
    assert len(body["daily"]) == 30 and body["search"]["zero_results"] == [["rioja", 1]]
    assert body["collecting_since"] == (now - timedelta(days=40)).astimezone(usage.MADRID).date().isoformat()
    assert body["devices"]["push_tokens"] == {"ios": 1, "android": 2}
    assert body["devices"]["active_push_tokens"] == {"1d": {"ios": 1, "android": 0}, "7d": {"ios": 1, "android": 1},
                                                     "30d": {"ios": 1, "android": 1}}
    assert body["devices"]["favorites_devices"] == 2
    assert admin.get("/admin/analytics?days=0").status_code == 422
    assert admin.get("/admin/analytics?days=366").status_code == 422


def test_admin_analytics_without_the_table(admin, db):
    db.fail_on("usage_events", "select", times=2)
    r = admin.get("/admin/analytics")
    assert r.status_code == 503 and "003_usage_events.sql" in r.json()["detail"]


def test_admin_texts(admin, db):
    now = datetime.now(timezone.utc)
    for i in range(5):
        db.tables["usage_events"].append({"id": i + 1, **ev((now - timedelta(minutes=i)).isoformat(), "ask",
                                                             text=f"q{i}", params={"understood": i % 2 == 0})})
    db.tables["usage_events"].append({"id": 10, **ev(now.isoformat(), "ask", text=None)})
    db.tables["usage_events"].append({"id": 11, **ev(now.isoformat(), "ask", platform="other", text="bot")})
    db.tables["usage_events"].append({"id": 12, **ev(now.isoformat(), "search", text="rioja", result_count=0)})

    r = admin.get("/admin/analytics/texts?kind=ask&limit=2&offset=1")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 5
    assert [(i["text"], i["understood"]) for i in body["items"]] == [("q1", False), ("q2", True)]
    assert set(body["items"][0]) == {"ts", "platform", "lang", "text", "understood"}

    search = admin.get("/admin/analytics/texts?kind=search").json()
    assert search["items"][0]["text"] == "rioja" and search["items"][0]["result_count"] == 0
    assert admin.get("/admin/analytics/texts?kind=ask&platform=other").json()["items"][0]["text"] == "bot"
    assert admin.get("/admin/analytics/texts?kind=recommend").status_code == 422


def test_unhandled_error_is_logged_as_500(app_client, monkeypatch):
    async def broken(*_):
        raise RuntimeError("boom")
    monkeypatch.setattr(main, "get_wines", broken)
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/search?query=x", headers={"User-Agent": IOS_UA}).status_code == 500
    assert events()[-1]["status"] == 500


def test_writer_loop_flushes_maintains_and_survives_errors(db, monkeypatch):
    monkeypatch.setattr(usage, "FLUSH_EVERY", 0.05)
    monkeypatch.setattr(usage, "_writer_task", None)

    def record(text):
        info = usage.start_event("search", {"type": "http", "method": "GET", "path": "/search",
                                            "headers": [(b"user-agent", IOS_UA.encode())],
                                            "query_string": f"query={text}".encode(), "client": ("1.2.3.4", 1)})
        usage.finish_event(info, 200)

    async def scenario():
        usage.start_usage_writer()
        record("one")
        await asyncio.sleep(0.3)
        assert [r["text"] for r in db.rows("usage_events")] == ["one"]
        assert usage._retention_day == usage.madrid_today()      # purge ran once
        assert salt_row(db) is not None

        db.fail_on("usage_events", "insert", times=1)             # one failed write
        record("two")
        await asyncio.sleep(0.3)
        assert len(usage._queue) == 1 and not usage._writer_task.done()

        usage._retry_at = 0.0
        record("three")
        await usage.shutdown_flush()                              # deploy: write what's left
        assert [r["text"] for r in db.rows("usage_events")] == ["one", "two", "three"]
        assert usage._writer_task is None

    asyncio.run(scenario())
