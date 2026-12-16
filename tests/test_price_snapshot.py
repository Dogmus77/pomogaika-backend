"""Catalogue snapshot: catalog_prices upsert, price_history only on change, failures
only logged, and the hook in main._refresh_wines."""

import asyncio
import time
from datetime import datetime, timezone

import pytest

import main
import prices
from tests.prices_helpers import db, wine  # noqa: F401 (fixture)
from wine_parser import Wine as ParserWine

T1 = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)


def history(db, wine_id=None):
    return [(r["wine_id"], r["effective_price"], r["regular_price"]) for r in db.rows("price_history")
            if wine_id is None or r["wine_id"] == wine_id]


def test_first_snapshot_records_every_wine_then_only_changes(db):
    wines = [wine("consum_1", 5.39, 3.99, discount_percent=26, brand="ROIXELA"),
             wine("mercadona_2", 2.5), wine("masymas_3", 4.0)]
    assert prices.write_snapshot(wines, T1) == {"wines": 3, "history": 3}
    assert sorted(history(db)) == [("consum_1", 3.99, 5.39), ("masymas_3", 4.0, 4.0), ("mercadona_2", 2.5, 2.5)]
    row = next(r for r in db.rows("catalog_prices") if r["id"] == "consum_1")
    assert row["price"] == 5.39 and row["discount_price"] == 3.99 and row["effective_price"] == 3.99
    assert row["discount_percent"] == 26 and row["brand"] == "ROIXELA" and row["store"] == "consum"
    assert row["last_seen_at"] == "2026-12-17T09:00:00Z"
    first_seen = row["first_seen_at"]

    # 30 minutes later: the Consum promo ends, mercadona goes up, masymas unchanged
    db.clock = "2026-12-17T09:30:00+00:00"
    wines = [wine("consum_1", 5.39), wine("mercadona_2", 2.6), wine("masymas_3", 4.0)]
    assert prices.write_snapshot(wines, T2) == {"wines": 3, "history": 2}
    assert history(db, "consum_1") == [("consum_1", 3.99, 5.39), ("consum_1", 5.39, 5.39)]
    assert len(history(db, "masymas_3")) == 1
    row = next(r for r in db.rows("catalog_prices") if r["id"] == "consum_1")
    assert row["discount_price"] is None and row["effective_price"] == 5.39
    assert row["first_seen_at"] == first_seen and row["last_seen_at"] == "2026-12-17T09:30:00Z"
    assert len(db.rows("catalog_prices")) == 3


def test_a_restart_reloads_the_last_prices_instead_of_duplicating_history(db, monkeypatch):
    prices.write_snapshot([wine("consum_1", 5.0), wine("consum_2", 6.0)], T1)
    monkeypatch.setattr(prices, "_last_effective", None)           # new process
    loads = len(db.ops("select", "catalog_prices"))
    assert prices.write_snapshot([wine("consum_1", 5.0), wine("consum_2", 5.5)], T2)["history"] == 1
    assert len(db.ops("select", "catalog_prices")) == loads + 1   # loaded once per process
    prices.write_snapshot([wine("consum_1", 5.0)], T2)
    assert len(db.ops("select", "catalog_prices")) == loads + 1


def test_invalid_and_duplicate_wines_are_skipped(db):
    wines = [wine("consum_1", 5.0), wine("consum_1", 7.0), wine("consum_2", 0.01)]
    wines[2].price = 0                                           # bad parse: no price
    assert prices.write_snapshot(wines, T1) == {"wines": 1, "history": 1}
    assert db.rows("catalog_prices")[0]["price"] == 5.0


def test_large_catalogues_are_written_and_loaded_in_batches(db, monkeypatch):
    wines = [wine(f"consum_{i}", 3.0) for i in range(1200)]
    prices.write_snapshot(wines, T1)
    assert len(db.ops("insert", "price_history")) == 3
    assert len(db.ops("upsert", "catalog_prices")) == 3
    db.rows("catalog_prices").extend({**db.rows("catalog_prices")[0], "id": f"old_{i}"} for i in range(1300))
    monkeypatch.setattr(prices, "_last_effective", None)
    loads = len(db.ops("select", "catalog_prices"))
    prices.write_snapshot(wines, T2)
    assert len(db.ops("select", "catalog_prices")) == loads + 3   # 2500 rows, 1000 per page
    assert len(db.rows("price_history")) == 1200                  # nothing changed


def test_failed_history_write_is_retried_on_the_next_refresh(db):
    prices.write_snapshot([wine("consum_1", 5.0)], T1)
    db.fail_on("price_history", "insert")
    with pytest.raises(Exception):
        prices.write_snapshot([wine("consum_1", 4.0)], T2)
    assert history(db, "consum_1") == [("consum_1", 5.0, 5.0)]
    prices.write_snapshot([wine("consum_1", 4.0)], T2)
    assert history(db, "consum_1") == [("consum_1", 5.0, 5.0), ("consum_1", 4.0, 4.0)]


def test_schedule_snapshot_returns_at_once_and_never_raises(db, monkeypatch, caplog):
    async def scenario():
        prices.schedule_snapshot([wine("consum_1", 5.0)])
        assert db.log == []                                      # nothing ran yet: no delay
        prices.schedule_snapshot([wine("consum_1", 4.0)])        # newer list replaces the pending one
        await prices._snapshot_task
    asyncio.run(scenario())
    assert history(db) == [("consum_1", 4.0, 4.0)]

    def no_supabase():
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in environment")
    monkeypatch.setattr(prices, "get_supabase", no_supabase)

    async def failing():
        prices.schedule_snapshot([wine("consum_1", 3.0)])
        await prices._snapshot_task                              # completes, does not raise
    asyncio.run(failing())
    assert "Price snapshot failed" in caplog.text

    prices.schedule_snapshot([wine("consum_1", 3.0)])            # no running loop: logged, no raise
    prices.schedule_snapshot([])


def test_main_refresh_snapshots_only_the_freshly_fetched_wines(db, monkeypatch):
    fetched = [ParserWine(id="consum_1", name="Vino", brand=None, price=5.0, price_per_liter=6.67,
                          store="consum", url=None, discount_price=4.0)]
    monkeypatch.setattr(main, "fetch_wines_sync", lambda postal_code: fetched)
    old_masymas = wine("masymas_9", 3.0)
    monkeypatch.setitem(main.wine_cache, "wines", [old_masymas])
    monkeypatch.setitem(main.wine_cache, "store_updated", {"masymas": time.time()})
    monkeypatch.setitem(main.wine_cache, "last_update", None)
    monkeypatch.setitem(main.wine_cache, "is_loading", True)

    async def scenario():
        await main._refresh_wines("46001")
        await prices._snapshot_task
    asyncio.run(scenario())

    assert {w.id for w in main.wine_cache["wines"]} == {"consum_1", "masymas_9"}   # carried over
    assert [r["id"] for r in db.rows("catalog_prices")] == ["consum_1"]           # not re-dated
    assert history(db) == [("consum_1", 4.0, 5.0)]


def test_main_refresh_is_unaffected_by_a_supabase_outage(db, monkeypatch):
    fetched = [ParserWine(id="consum_1", name="Vino", brand="B", price=5.0, price_per_liter=6.67,
                          store="consum", url="")]
    monkeypatch.setattr(main, "fetch_wines_sync", lambda postal_code: fetched)
    monkeypatch.setitem(main.wine_cache, "wines", [])
    monkeypatch.setitem(main.wine_cache, "store_updated", {})
    monkeypatch.setitem(main.wine_cache, "is_loading", True)
    db.fail_on("catalog_prices", "select", times=10)

    async def scenario():
        await main._refresh_wines("46001")
        await prices._snapshot_task
    asyncio.run(scenario())
    assert [w.id for w in main.wine_cache["wines"]] == ["consum_1"]
    assert main.wine_cache["is_loading"] is False
