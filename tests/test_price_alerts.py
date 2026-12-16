"""Daily price-drop push: reference-price rules, one push per device per day, texts,
idempotency of the daily run. Fake Supabase, fake FCM; nothing is sent."""

import asyncio
from datetime import date

import pytest

import price_alerts as pa
from price_alerts import Drop, push_text, short_wine_name, format_price
from tests.prices_helpers import catalogue, db, pushes, utc, wine  # noqa: F401 (fixtures)

# December: Madrid is UTC+1, so 10:00 UTC = 11:00 Madrid.
DAY1 = utc(2026, 12, 17, 10, 5)
DAY2 = utc(2026, 12, 18, 10, 5)
DAY3 = utc(2026, 12, 19, 10, 5)
DAY4 = utc(2026, 12, 20, 10, 5)


def run(coro):
    return asyncio.run(coro)


def job(now, *, dry_run=False, force=False):
    return run(pa.run_price_drop_job(dry_run=dry_run, force=force, now=now))


def add_device(db, device_id="device-0001", lang="ru", alerts=True, token=None, platform="ios"):
    db.rows("device_tokens").append({
        "device_id": device_id, "fcm_token": token or f"tok-{device_id}", "platform": platform,
        "language": lang, "price_alerts": alerts,
    })


def add_favorite(db, wine_id, reference, device_id="device-0001", notified_at=None):
    db.rows("device_favorites").append({
        "device_id": device_id, "wine_id": wine_id, "reference_price": reference,
        "added_at": "2026-12-01T10:00:00+00:00", "last_notified_at": notified_at,
        "last_notified_price": None,
    })


def ref(db, wine_id, device_id="device-0001"):
    return next(r["reference_price"] for r in db.rows("device_favorites")
                if r["wine_id"] == wine_id and r["device_id"] == device_id)


def state(db):
    return db.rows("app_state")[0]["value"]


# --- reference-price state transitions --------------------------------------------------

def test_drop_pushes_then_low_price_does_not_repeat_then_rise_and_drop_pushes_again(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    promo = wine("consum_1", 7.95, 5.95, name="Vino Tinto Crianza D.O. Rioja", brand="VIÑA POMAL")

    # day 1: 7.95 -> 5.95 is a 25% drop: one push, reference follows the notified price
    catalogue.set([promo])
    report = job(DAY1)
    assert len(pushes.messages) == 1
    msg = pushes.messages[0]
    assert msg["device_id"] == "device-0001" and msg["fcm_token"] == "tok-device-0001"
    assert msg["title"] == "\U0001F3F7️ Цена упала"
    assert msg["body"] == "Vino Tinto Crianza D.O. Rioja (Viña Pomal) подешевело: 7,95 → 5,95 € в Consum"
    assert msg["data"] == {"type": "price_drop", "wine_id": "consum_1"}
    assert ref(db, "consum_1") == 5.95
    fav = db.rows("device_favorites")[0]
    assert fav["last_notified_price"] == 5.95 and fav["last_notified_at"].startswith("2026-12-17")
    assert report["sent"]["sent"] == 1 and state(db)["last_run"] == "2026-12-17"

    # day 2: still 5.95 -> no push, reference unchanged
    job(DAY2)
    assert len(pushes.messages) == 1
    assert ref(db, "consum_1") == 5.95

    # day 3: promo over, back to 7.95 -> no push, reference ratchets up
    catalogue.set([wine("consum_1", 7.95)])
    job(DAY3)
    assert len(pushes.messages) == 1
    assert ref(db, "consum_1") == 7.95

    # day 4: new promo -> notified again
    catalogue.set([promo])
    job(DAY4)
    assert len(pushes.messages) == 2
    assert ref(db, "consum_1") == 5.95


def test_small_drops_do_not_push_and_threshold_is_95_percent(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 10.00)
    add_favorite(db, "consum_2", 10.00)
    catalogue.set([wine("consum_1", 10.0, 9.51),    # 4.9% off: below the threshold
                   wine("consum_2", 10.0, 9.50)])   # exactly 95%: counts
    job(DAY1)
    assert [m["data"] for m in pushes.messages] == [{"type": "price_drop", "wine_id": "consum_2"}]
    assert ref(db, "consum_1") == 10.00 and ref(db, "consum_2") == 9.50


def test_gradual_drop_is_measured_from_the_reference_not_yesterday(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 10.00)
    catalogue.set([wine("consum_1", 9.60)])          # -4%: nothing, reference stays 10
    job(DAY1)
    catalogue.set([wine("consum_1", 9.40)])          # -6% vs 10 (only -2% vs yesterday)
    job(DAY2)
    assert len(pushes.messages) == 1
    assert "10,00 → 9,40" in pushes.messages[0]["body"]


def test_reference_starts_when_missing_and_unknown_wines_are_left_alone(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", None)               # synced without a price
    add_favorite(db, "dia_9", 3.00)                  # DIA is gone from the catalogue
    catalogue.set([wine("consum_1", 4.20)])
    job(DAY1)
    assert pushes.messages == []
    assert ref(db, "consum_1") == 4.20
    assert ref(db, "dia_9") == 3.00


def test_implausible_drop_is_not_notified(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 10.00)
    catalogue.set([wine("consum_1", 10.0, 2.50)])    # -75%: parser error, not a promo
    report = job(DAY1)
    assert pushes.messages == []
    assert report["skipped"]["implausible_drop"] == 1
    assert ref(db, "consum_1") == 10.00


def test_alerts_off_or_no_token_means_no_push_and_reference_kept(db, catalogue, pushes):
    add_device(db, "device-off", alerts=False)
    add_favorite(db, "consum_1", 7.95, device_id="device-off")
    add_favorite(db, "consum_1", 7.95, device_id="device-no-token")
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    report = job(DAY1)
    assert pushes.messages == []
    assert report["skipped"]["no_token_or_alerts_off"] == 2
    assert ref(db, "consum_1", "device-off") == 7.95


def test_failed_delivery_keeps_reference_and_marks_run_failed(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    pushes.fail_devices.add("device-0001")
    with pytest.raises(pa.JobError):
        job(DAY1)
    assert ref(db, "consum_1") == 7.95
    assert state(db)["status"] == "failed" and "last_run" not in state(db)

    pushes.fail_devices.clear()                      # the scheduler retries later that day
    job(DAY1.replace(hour=10, minute=25))
    assert len(pushes.messages) == 2 and pushes.calls[-1][0]["device_id"] == "device-0001"
    assert ref(db, "consum_1") == 5.95 and state(db)["last_run"] == "2026-12-17"


# --- one push per device per day ---------------------------------------------------------

def test_several_wines_go_into_one_push(db, catalogue, pushes):
    add_device(db)
    add_device(db, "device-0002", lang="en")
    for wid in ("consum_1", "consum_2", "mercadona_3"):
        add_favorite(db, wid, 8.00)
        add_favorite(db, wid, 8.00, device_id="device-0002")
    catalogue.set([wine("consum_1", 8.0, 6.0), wine("consum_2", 8.0, 7.0),
                   wine("mercadona_3", 8.0, 5.0)])
    job(DAY1)
    assert len(pushes.calls) == 1
    by_device = {m["device_id"]: m for m in pushes.messages}
    assert set(by_device) == {"device-0001", "device-0002"}
    assert by_device["device-0001"]["title"] == "\U0001F3F7️ Цены упали"
    assert by_device["device-0001"]["body"] == "3 вина из избранного подешевели"
    assert by_device["device-0001"]["data"] == {"type": "price_drop"}
    assert by_device["device-0002"]["body"] == "3 wines from your favorites are cheaper now"
    assert all(ref(db, w, d) < 8.0 for w in ("consum_1", "consum_2", "mercadona_3")
               for d in ("device-0001", "device-0002"))


def test_second_run_the_same_day_never_pushes_the_same_device_again(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    add_favorite(db, "consum_2", 9.00)
    catalogue.set([wine("consum_1", 7.95, 5.95), wine("consum_2", 9.00)])
    job(DAY1)
    assert len(pushes.messages) == 1

    # later that day another favorite drops and the admin forces a run
    catalogue.set([wine("consum_1", 7.95, 5.95), wine("consum_2", 9.00, 6.00)])
    report = job(DAY1.replace(hour=15), force=True)
    assert len(pushes.messages) == 1
    assert report["skipped"]["already_notified_today"] == 1
    assert ref(db, "consum_2") == 9.00               # kept: it notifies tomorrow

    job(DAY2)
    assert len(pushes.messages) == 2
    assert pushes.messages[-1]["data"] == {"type": "price_drop", "wine_id": "consum_2"}


def test_same_day_guard_survives_a_failed_database_mark(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    db.fail_on("device_favorites", "update", times=5)  # last_notified_at is not written
    job(DAY1)
    assert len(pushes.messages) == 1 and ref(db, "consum_1") == 7.95
    job(DAY1.replace(hour=16), force=True)              # same process: in-memory guard holds
    assert len(pushes.messages) == 1


# --- daily run idempotency ----------------------------------------------------------------

def test_run_is_once_per_day_across_restarts(db, catalogue, pushes, monkeypatch):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])

    assert run(pa.scheduler_tick(DAY1)) is not None
    assert len(pushes.messages) == 1
    assert run(pa.scheduler_tick(DAY1.replace(minute=15))) is None      # in-memory: done today

    # restart: memory is gone, the app_state row still says today is done
    monkeypatch.setattr(pa, "_done_date", None)
    pa._pushed_on.clear()
    add_favorite(db, "consum_1", 7.95, device_id="device-0002")
    add_device(db, "device-0002")
    result = run(pa.scheduler_tick(DAY1.replace(minute=25)))
    assert result == {"status": "already_done", "last_run": "2026-12-17"}
    assert len(pushes.messages) == 1
    assert run(pa.scheduler_tick(DAY1.replace(minute=35))) is None      # cached again

    assert run(pa.scheduler_tick(DAY2)) is not None                    # next day runs
    assert [m["device_id"] for m in pushes.calls[-1]] == ["device-0002"]


def test_scheduler_runs_only_between_11_and_21_madrid(db, catalogue, pushes):
    catalogue.set([wine("consum_1", 5.0)])
    assert run(pa.scheduler_tick(utc(2026, 12, 17, 9, 59))) is None     # 10:59 Madrid
    assert run(pa.scheduler_tick(utc(2026, 12, 17, 20, 0))) is None     # 21:00 Madrid
    assert db.log == []
    assert run(pa.scheduler_tick(utc(2026, 12, 17, 10, 0))) is not None  # 11:00 Madrid
    # summer time: 11:00 Madrid = 09:00 UTC
    assert pa.in_run_window(utc(2027, 7, 1, 9, 0)) and not pa.in_run_window(utc(2027, 7, 1, 8, 59))


def test_another_process_running_blocks_and_a_stale_claim_is_taken_over(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    db.rows("app_state").append({"key": pa.STATE_KEY, "updated_at": "x", "value": {
        "run_id": "other", "status": "running", "started_at": "2026-12-17T10:00:00+00:00"}})

    assert job(DAY1) == {"status": "busy", "started_at": "2026-12-17T10:00:00+00:00"}
    assert pushes.messages == []

    job(DAY1.replace(minute=40))                     # 35 min later: the other one crashed
    assert len(pushes.messages) == 1 and state(db)["status"] == "done"


def test_losing_the_compare_and_set_race_does_not_run(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    job(DAY1)                                        # creates the state row
    assert len(pushes.messages) == 1

    def other_process_claims_first(fake):
        fake.rows("app_state")[0]["value"]["run_id"] = "someone-else"
        fake.hooks.clear()
    db.hooks[("app_state", "update")] = other_process_claims_first
    assert job(DAY2) == {"status": "busy"}
    assert len(pushes.messages) == 1


def test_two_concurrent_runs_in_one_process_run_once(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])

    async def both():
        return await asyncio.gather(pa.run_price_drop_job(dry_run=False, now=DAY1),
                                    pa.run_price_drop_job(dry_run=False, now=DAY1))
    first, second = run(both())
    assert second == {"status": "busy"} and "pushes" in first
    assert len(pushes.messages) == 1


def test_empty_or_stale_catalogue_fails_the_run_without_pushing(db, catalogue, pushes):
    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    with pytest.raises(pa.JobError, match="empty"):
        job(DAY1)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    catalogue.cache["last_update"] -= 3 * 3600
    with pytest.raises(pa.JobError, match="stale"):
        job(DAY1.replace(minute=15))
    assert pushes.messages == [] and state(db)["status"] == "failed"


def test_dry_run_reports_but_sends_and_writes_nothing(db, catalogue, pushes):
    add_device(db, lang="es")
    add_favorite(db, "consum_1", 7.95)
    add_favorite(db, "consum_2", 3.00)
    catalogue.set([wine("consum_1", 7.95, 5.95, name="Vino Tinto Crianza D.O. Rioja"),
                   wine("consum_2", 3.50)])
    report = job(DAY1, dry_run=True)
    assert report["dry_run"] is True and report["date"] == "2026-12-17"
    assert report["pushes"] == [{
        "device_id": "device-0001", "platform": "ios", "lang": "es",
        "title": "\U0001F3F7️ Bajada de precio",
        "body": "Vino Tinto Crianza D.O. Rioja: 7,95 → 5,95 € en Consum",
        "data": {"type": "price_drop", "wine_id": "consum_1"},
        "wines": [{"id": "consum_1", "store": "consum", "name": "Vino Tinto Crianza D.O. Rioja",
                   "from": 7.95, "to": 5.95}],
    }]
    assert report["reference_updates"] == {"raise": 1, "initialize": 0}
    assert pushes.calls == [] and db.writes() == []


def test_admin_endpoint_defaults_to_dry_run(db, catalogue, pushes):
    from fastapi.testclient import TestClient
    import main
    from auth import require_admin

    add_device(db)
    add_favorite(db, "consum_1", 7.95)
    catalogue.set([wine("consum_1", 7.95, 5.95)])
    main.app.dependency_overrides[require_admin] = lambda: object()
    try:
        client = TestClient(main.app)
        r = client.post("/admin/jobs/price-drops")
        assert r.status_code == 200 and r.json()["dry_run"] is True
        assert len(r.json()["pushes"]) == 1 and pushes.calls == [] and db.writes() == []
        r = client.post("/admin/jobs/price-drops?dry_run=false")
        assert r.status_code == 200 and r.json()["dry_run"] is False
        assert len(pushes.messages) == 1
    finally:
        main.app.dependency_overrides.clear()
    assert TestClient(main.app).post("/admin/jobs/price-drops").status_code == 422  # no auth header


# --- texts --------------------------------------------------------------------------------

def d(old=7.95, new=5.95, name="Vino Tinto Crianza D.O. Rioja", brand="", store="consum", wid="consum_1"):
    return Drop(wine_id=wid, name=name, brand=brand, store=store, old=old, new=new)


@pytest.mark.parametrize("lang, title, body", [
    ("ru", "Цена упала", "Vino Tinto Crianza D.O. Rioja подешевело: 7,95 → 5,95 € в Consum"),
    ("uk", "Ціна впала", "Vino Tinto Crianza D.O. Rioja подешевшало: 7,95 → 5,95 € у Consum"),
    ("be", "Цана ўпала", "Vino Tinto Crianza D.O. Rioja патаннела: 7,95 → 5,95 € у Consum"),
    ("en", "Price drop", "Vino Tinto Crianza D.O. Rioja: €7.95 → €5.95 at Consum"),
    ("es", "Bajada de precio", "Vino Tinto Crianza D.O. Rioja: 7,95 → 5,95 € en Consum"),
])
def test_single_wine_text_in_five_languages(lang, title, body):
    assert push_text(lang, [d()]) == ("\U0001F3F7️ " + title, body)


@pytest.mark.parametrize("lang, n, body", [
    ("ru", 2, "2 вина из избранного подешевели"),
    ("ru", 5, "5 вин из избранного подешевели"),
    ("ru", 21, "21 вино из избранного подешевело"),
    ("ru", 12, "12 вин из избранного подешевели"),
    ("uk", 3, "3 вина з обраного подешевшали"),
    ("uk", 11, "11 вин з обраного подешевшали"),
    ("be", 4, "4 віны з абранага патаннелі"),
    ("be", 7, "7 він з абранага патаннелі"),
    ("en", 2, "2 wines from your favorites are cheaper now"),
    ("es", 6, "6 vinos de tus favoritos han bajado de precio"),
])
def test_several_wines_text_and_plurals(lang, n, body):
    title, text = push_text(lang, [d(wid=f"consum_{i}") for i in range(n)])
    assert text == body
    assert title == "\U0001F3F7️ " + {"ru": "Цены упали", "uk": "Ціни впали", "be": "Цэны ўпалі",
                                           "en": "Prices dropped", "es": "Bajadas de precio"}[lang]


def test_every_language_has_every_template():
    for lang in pa.LANGS:
        for n in (1, 2, 5):
            title, body = push_text(lang, [d(wid=f"w{i}") for i in range(n)])
            assert title and body and "{" not in body


def test_unknown_language_falls_back_to_russian():
    assert push_text("de", [d()])[0] == "\U0001F3F7️ Цена упала"


def test_number_format():
    assert format_price(7.95, "ru") == "7,95" and format_price(7.95, "es") == "7,95"
    assert format_price(7.95, "uk") == "7,95" and format_price(7.95, "be") == "7,95"
    assert format_price(7.95, "en") == "7.95"
    assert format_price(12.5, "ru") == "12,50" and format_price(3, "en") == "3.00"


def test_long_names_are_trimmed_at_a_word():
    name = "Vino tinto tempranillo crianza Señorío de los Llanos DO Valdepeñas"
    short = short_wine_name(name)
    assert len(short) <= pa.MAX_NAME_LEN and short.endswith("…")
    assert short == "Vino tinto tempranillo crianza Señorío de los…"
    assert short_wine_name("Vino tinto Borsao DO Campo de Borja") == "Vino tinto Borsao DO Campo de Borja"


def test_names_lose_bottle_size_and_shouting_and_gain_a_missing_brand():
    assert short_wine_name("VINO RIBERA DEL DUERO BARDOS VIÑEDOS DE ALTURA 75 CL", "BARDOS") == \
        "Vino Ribera del Duero Bardos Viñedos de Altura"
    assert short_wine_name("Vino Tinto Joven D.O. Utiel-Requena", "M.VERDELLANO") == \
        "Vino Tinto Joven D.O. Utiel-Requena (M.Verdellano)"
    long_with_brand = short_wine_name("Vino Tinto Reserva Selección Especial D.O.Ca. Rioja Alta", "MARQUÉS DE CÁCERES")
    assert long_with_brand == "Vino Tinto Reserva Selección… (Marqués de Cáceres)"
    assert len(long_with_brand) <= pa.MAX_NAME_WITH_BRAND_LEN
    assert short_wine_name("", "CONDIS") == "Condis"


def test_devices_notified_on_uses_madrid_day():
    rows = [{"device_id": "a", "last_notified_at": "2026-12-17T23:30:00+00:00"},  # 00:30 on the 18th
            {"device_id": "b", "last_notified_at": "2026-12-17T10:00:00+00:00"},
            {"device_id": "c", "last_notified_at": None}]
    assert pa.devices_notified_on(rows, date(2026, 12, 17)) == {"b"}
    assert pa.devices_notified_on(rows, date(2026, 12, 18)) == {"a"}
