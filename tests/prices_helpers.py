"""Fixtures and builders shared by the 2.4 price tests (imported by each test module,
so no conftest.py is needed). Nothing here talks to a network: Supabase is the
in-memory fake and pushes go to a recorder."""

import asyncio
import time
from datetime import datetime, timezone

import pytest

import ai_routes
import price_alerts
import prices
import supabase_client
from main import WineResponse
from tests.fake_supabase import FakeSupabase


def wine(wine_id: str, price: float, discount_price=None, *, store=None, name=None, brand="",
         wine_type="tinto", discount_percent=None) -> WineResponse:
    return WineResponse(
        id=wine_id, name=name or f"Vino {wine_id}", brand=brand, price=price,
        price_per_liter=round(price / 0.75, 2), store=store or wine_id.split("_")[0], url="",
        wine_type=wine_type, discount_price=discount_price, discount_percent=discount_percent,
    )


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class Catalogue:
    """Stands in for main's wine cache."""

    def __init__(self, wines=()):
        self.cache = {"wines": list(wines), "last_update": time.time(), "is_loading": False}
        self.calls = 0

    def set(self, wines):
        self.cache["wines"] = list(wines)
        self.cache["last_update"] = time.time()

    async def get_wines(self, postal_code: str = "46001"):
        self.calls += 1
        return self.cache["wines"]

    def bind(self):
        ready = asyncio.Event()
        ready.set()
        prices.bind_catalogue(get_wines=self.get_wines, wine_cache=self.cache, cache_ready=ready)
        return self


class PushRecorder:
    """Replaces push_notifications.send_push_to_devices: records, never sends."""

    def __init__(self):
        self.calls: list[list[dict]] = []
        self.fail_devices: set[str] = set()

    def __call__(self, messages):
        self.calls.append(list(messages))
        delivered = [m["device_id"] for m in messages if m["device_id"] not in self.fail_devices]
        return {"sent": len(delivered), "failed": len(messages) - len(delivered), "cleaned": 0,
                "delivered": delivered}

    @property
    def messages(self) -> list[dict]:
        return [m for call in self.calls for m in call]


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    for module in (prices, price_alerts, supabase_client):
        monkeypatch.setattr(module, "get_supabase", lambda: fake)
    monkeypatch.setattr(prices, "reset_supabase", lambda: None)
    monkeypatch.setattr(prices, "_last_effective", None)
    monkeypatch.setattr(price_alerts, "_done_date", None)
    price_alerts._pushed_on.clear()
    ai_routes._hits.clear()
    yield fake
    price_alerts._pushed_on.clear()


@pytest.fixture
def catalogue(monkeypatch):
    previous = prices._catalogue
    cat = Catalogue().bind()
    yield cat
    prices._catalogue = previous


@pytest.fixture
def pushes(monkeypatch):
    recorder = PushRecorder()
    monkeypatch.setattr(price_alerts, "send_push_to_devices", recorder)
    return recorder
