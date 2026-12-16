"""POST /scan with a fake Claude client: no network, no API key."""

import base64
import io
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

import ai_routes
import claude_client

MDC_CRIANZA = {
    "is_wine": True, "readable": True, "producer": "Marqués de Cáceres", "name": "Crianza",
    "wine_type": "tinto", "region": "Rioja", "grape": "Tempranillo", "vintage": "Cosecha 2020",
    "summary": "Классическая риоха с нотами вишни и ванили. Подайте к ягнёнку или выдержанному сыру.",
    "search_terms": ["Marqués de Cáceres"],
}
NOT_WINE = {"is_wine": False, "readable": False, "producer": None, "name": None, "wine_type": None,
            "region": None, "grape": None, "vintage": None, "summary": "", "search_terms": []}


class FakeMessages:
    def __init__(self):
        self.calls = []
        self.reply: dict = MDC_CRIANZA
        self.stop_reason = "end_turn"

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="text", text=json.dumps(self.reply, ensure_ascii=False))],
            usage=SimpleNamespace(input_tokens=1700, output_tokens=180),
        )


class FakeClaude:
    def __init__(self):
        self.messages = FakeMessages()

    def with_options(self, **_):
        return self


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(claude_client, "_client", fake)
    ai_routes._hits.clear()
    ai_routes._scan_daily.clear()
    yield fake.messages
    ai_routes._hits.clear()
    ai_routes._scan_daily.clear()


@pytest.fixture
def client(catalogue):
    app = FastAPI()
    app.include_router(ai_routes.router)

    async def wine_catalogue():
        return catalogue
    app.state.wine_catalogue = wine_catalogue
    return TestClient(app)


def image_b64(size=(800, 600), fmt="JPEG", mode="RGB") -> str:
    img = Image.new(mode, size, (120, 20, 40) if mode == "RGB" else (120, 20, 40, 128))
    buf = io.BytesIO()
    img.save(buf, fmt)
    return base64.b64encode(buf.getvalue()).decode()


def scan(client, ip="10.0.0.1", **overrides):
    body = {"device_id": "device-1", "lang": "ru", "stores": ["consum", "masymas"],
            "image": image_b64()}
    body.update(overrides)
    return client.post("/scan", json=body, headers={"X-Forwarded-For": ip})


def sent_image(call) -> Image.Image:
    block = call["messages"][0]["content"][0]
    return Image.open(io.BytesIO(base64.b64decode(block["source"]["data"])))


# --- 200 ------------------------------------------------------------------------------

def test_recognized(client, fake):
    r = scan(client)
    assert r.status_code == 200
    body = r.json()
    assert body["recognized"] is True
    assert body["label"] == {"producer": "Marqués de Cáceres", "name": "Crianza", "wine_type": "tinto",
                             "region": "Rioja", "grape": "Tempranillo", "vintage": "2020"}
    assert body["summary"].startswith("Классическая риоха")
    assert {w["id"] for w in body["matches"]} == {"consum_12324", "masymas_786"}   # enabled stores only
    assert body["similar"] == []

    (call,) = fake.calls
    assert call["model"] == "claude-haiku-5-5"
    assert call["thinking"] == {"type": "disabled"}
    assert call["output_config"]["effort"] == "low"
    assert call["output_config"]["format"]["type"] == "json_schema"
    image_block, text_block = call["messages"][0]["content"]
    assert image_block["type"] == "image" and image_block["source"]["media_type"] == "image/jpeg"
    assert text_block == {"type": "text", "text": "Language for the summary: Russian."}


def test_no_match_gives_similar(client, fake):
    fake.reply = {**MDC_CRIANZA, "producer": "Vega Sicilia", "name": "Valbuena 5º",
                  "region": "Ribera del Duero", "grape": "Tinto Fino", "search_terms": ["Valbuena"]}
    body = scan(client, stores=None).json()
    assert body["recognized"] is True and body["matches"] == []
    assert body["similar"] and all(w["region"] == "Ribera del Duero" for w in body["similar"])


def test_not_a_wine(client, fake):
    fake.reply = NOT_WINE
    assert scan(client).json() == {"recognized": False}


def test_wine_without_a_readable_name_is_not_recognized(client, fake):
    fake.reply = {**MDC_CRIANZA, "producer": None, "name": None}
    assert scan(client).json() == {"recognized": False}


def test_big_photo_is_downscaled_and_png_becomes_jpeg(client, fake):
    assert scan(client, image=image_b64((3000, 2000))).status_code == 200
    assert max(sent_image(fake.calls[-1]).size) == 1024
    assert scan(client, image=image_b64((500, 900), "PNG", "RGBA")).status_code == 200
    img = sent_image(fake.calls[-1])
    assert img.format == "JPEG" and img.size == (500, 900)


def test_data_url_prefix_is_tolerated(client, fake):
    r = scan(client, image="data:image/jpeg;base64," + image_b64())
    assert r.status_code == 200 and r.json()["recognized"] is True


def test_ask_still_sends_plain_text_without_thinking(client, fake):
    fake.reply = {"understood": False, "mode": "party", "meal_time": None, "dishes": [],
                  "cooking_method": None, "cuisine": None, "min_price": None, "max_price": None,
                  "party_wine_preference": None, "party_occasion": None}
    assert client.post("/ask", json={"text": "hola", "lang": "es"}).json() == {"understood": False}
    (call,) = fake.calls
    assert isinstance(call["messages"][0]["content"], str) and "thinking" not in call


# --- 502 ------------------------------------------------------------------------------

def test_model_failure_is_502_and_does_not_use_up_a_scan(client, fake):
    fake.stop_reason = "max_tokens"
    r = scan(client)
    assert r.status_code == 502
    assert sum(ai_routes._scan_daily.values()) == 0


# --- 413 ------------------------------------------------------------------------------

def test_413_base64_over_limit(client, fake):
    r = scan(client, image="A" * (ai_routes.SCAN_MAX_IMAGE_B64 + 4))
    assert r.status_code == 413
    assert fake.calls == []


def test_413_body_far_over_limit(client, fake):
    r = scan(client, image="A" * (3 * 1024 * 1024))
    assert r.status_code == 413
    assert fake.calls == []


# --- 422 ------------------------------------------------------------------------------

@pytest.mark.parametrize("overrides", [
    {"device_id": ""},
    {"device_id": "x" * 200},
    {"lang": "de"},
    {"stores": []},
    {"stores": ["dia"]},
    {"image": "not base64 at all!"},
    {"image": base64.b64encode(b"just some bytes, not a picture").decode()},
    {"image": image_b64(fmt="GIF", mode="RGB")},
])
def test_422(client, fake, overrides):
    r = scan(client, **overrides)
    assert r.status_code == 422, r.text
    assert fake.calls == []


def test_422_missing_fields_and_bad_json(client, fake):
    assert client.post("/scan", json={"lang": "ru"}).status_code == 422
    assert client.post("/scan", content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 422
    assert fake.calls == []


def test_422_does_not_echo_the_photo(client, fake):
    r = scan(client, image=12345)
    assert r.status_code == 422 and "12345" not in r.text


def test_unknown_store_ids_are_dropped(client, fake):
    body = scan(client, stores=["dia", "consum"]).json()
    assert [w["id"] for w in body["matches"]] == ["consum_12324"]


# --- 429 ------------------------------------------------------------------------------

def test_429_per_ip_per_minute(client, fake):
    for i in range(ai_routes.SCAN_PER_IP_PER_MINUTE):
        assert scan(client, device_id=f"d{i}").status_code == 200
    assert scan(client, device_id="another").status_code == 429
    assert scan(client, ip="10.0.0.2", device_id="another").status_code == 200


def test_429_per_device_per_day(client, fake):
    for i in range(ai_routes.SCAN_PER_DEVICE_PER_DAY):
        assert scan(client, ip=f"10.1.0.{i}").status_code == 200
    r = scan(client, ip="10.2.0.1")
    assert r.status_code == 429
    assert len(fake.calls) == ai_routes.SCAN_PER_DEVICE_PER_DAY
    assert scan(client, ip="10.2.0.2", device_id="device-2").status_code == 200
