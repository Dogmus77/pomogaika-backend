"""GET /deals: promo filter, sorting, stores/wine_type filters, per-store cap, paging."""

from collections import Counter

import pytest
from fastapi.testclient import TestClient

import main
import prices
from tests.prices_helpers import catalogue, wine  # noqa: F401 (fixture)


@pytest.fixture
def client():
    return TestClient(main.app)


def ids(response):
    return [w["id"] for w in response.json()["wines"]]


def test_only_promotions_best_discount_first_then_cheaper(client, catalogue):
    catalogue.set([
        wine("consum_1", 10.0, 8.0),            # 20%
        wine("consum_2", 5.0, 4.0),             # 20%, cheaper -> before consum_1
        wine("masymas_3", 5.99, 2.99, discount_percent=50),
        wine("condis_4", 6.0),                  # no promo
        wine("condis_5", 6.0, 6.0),             # "promo" at the same price
        wine("condis_6", 6.0, 6.5),             # promo above the price: bad data
        wine("mercadona_7", 10.0, 2.0),         # -80%: parser error
        wine("froiz_8", 3.0, 2.85),             # 5%
    ])
    r = client.get("/deals")
    assert r.status_code == 200
    assert ids(r) == ["masymas_3", "consum_2", "consum_1", "froiz_8"]
    assert r.json()["total"] == 4
    first = r.json()["wines"][0]
    assert first["price"] == 5.99 and first["discount_price"] == 2.99 and first["discount_percent"] == 50
    # discount_percent filled in when the store didn't report it, without touching the cache
    assert r.json()["wines"][1]["discount_percent"] == 20
    assert catalogue.cache["wines"][1].discount_percent is None


def test_stores_param(client, catalogue):
    catalogue.set([wine("consum_1", 10, 8), wine("masymas_2", 10, 8), wine("dia_3", 10, 5),
                   wine("hiperber_4", 10, 7), wine("alcampo_5", 10, 9)])
    assert set(ids(client.get("/deals"))) == {"consum_1", "masymas_2", "hiperber_4"}  # alcampo: not in 2.4
    assert set(ids(client.get("/deals?stores=consum,masymas"))) == {"consum_1", "masymas_2"}
    assert set(ids(client.get("/deals?stores=CONSUM, hiperber"))) == {"consum_1", "hiperber_4"}
    assert ids(client.get("/deals?stores=dia")) == []          # not a 2.4 store
    assert len(ids(client.get("/deals?stores="))) == 3         # empty = absent


def test_wine_type_filter(client, catalogue):
    catalogue.set([wine("consum_1", 10, 8, wine_type="tinto"), wine("consum_2", 10, 8, wine_type="blanco")])
    assert ids(client.get("/deals?wine_type=blanco")) == ["consum_2"]


def test_no_store_fills_more_than_30_percent_of_a_page(client, catalogue):
    # consum has the 20 best discounts; three other chains 5 promos each
    wines = [wine(f"consum_{i}", 10.0, round(5.0 + i * 0.05, 2)) for i in range(20)]
    for store in ("masymas", "condis", "froiz"):
        wines += [wine(f"{store}_{i}", 10.0, round(8.0 + i * 0.1, 2)) for i in range(5)]
    catalogue.set(wines)

    page1 = client.get("/deals?limit=10").json()
    assert page1["total"] == 35
    per_store = Counter(w["store"] for w in page1["wines"])
    assert len(page1["wines"]) == 10 and per_store["consum"] == 3      # ceil(30% of 10)
    assert ids(client.get("/deals?limit=10"))[0] == "consum_0"         # best deal still first

    # pages are consistent and cover every deal exactly once
    seen = []
    for offset in range(0, 40, 10):
        seen += ids(client.get(f"/deals?limit=10&offset={offset}"))
    assert len(seen) == 35 and len(set(seen)) == 35
    # once the other chains run out, consum fills the remaining pages
    last = client.get("/deals?limit=10&offset=30").json()["wines"]
    assert [w["store"] for w in last] == ["consum"] * 5


def test_single_store_pages_are_full(client, catalogue):
    catalogue.set([wine(f"consum_{i}", 10.0, 9.0 - i * 0.1) for i in range(12)])
    r = client.get("/deals?stores=consum&limit=5")
    assert len(r.json()["wines"]) == 5 and r.json()["total"] == 12
    assert ids(r) == [f"consum_{i}" for i in range(11, 6, -1)]


def test_limit_and_offset_bounds(client, catalogue):
    catalogue.set([wine(f"consum_{i:03d}", 10.0, 9.0) for i in range(150)])
    assert len(ids(client.get("/deals?stores=consum"))) == 40            # default
    assert len(ids(client.get("/deals?stores=consum&limit=500"))) == 100
    assert len(ids(client.get("/deals?stores=consum&limit=0"))) == 1
    assert len(ids(client.get("/deals?stores=consum&offset=140"))) == 10
    assert ids(client.get("/deals?stores=consum&offset=-5"))[0] == "consum_000"


def test_updated_at_and_empty_catalogue(client, catalogue):
    catalogue.set([])
    catalogue.cache["last_update"] = 1797500000                             # 2026-12-17 09:33:20 UTC
    r = client.get("/deals?lang=es")
    assert r.status_code == 200
    assert r.json() == {"wines": [], "total": 0, "updated_at": "2026-12-17T09:33:20Z"}
    catalogue.cache["last_update"] = None
    assert client.get("/deals").json()["updated_at"] is None


def test_history_drop_hook_is_merged_without_duplicates(client, catalogue, monkeypatch):
    catalogue.set([wine("consum_1", 10, 8), wine("consum_2", 10)])

    async def fake_history(pool):
        return [wine("consum_2", 10, 9), wine("consum_1", 10, 8)]
    monkeypatch.setattr(prices, "history_drops", fake_history)
    assert ids(client.get("/deals")) == ["consum_1", "consum_2"]


def test_cap_per_store_unit():
    class W:
        def __init__(self, i, store):
            self.id, self.store, self.price, self.discount_price = f"{store}_{i}", store, 10.0, 9.0 - i * 0.01
    items = sorted([W(i, "a") for i in range(8)] + [W(i, "b") for i in range(2)], key=prices._deal_key)
    page = prices.cap_per_store(items, limit=4, offset=0)
    assert Counter(w.store for w in page) == {"a": 2, "b": 2}
    assert len(prices.cap_per_store(items, limit=4, offset=8)) == 2
