"""The Supabase clients: one connection per request in flight, and the right key everywhere. No network."""

import httpx
import pytest

import supabase_client as sc

KEY, USER_JWT = "eyJh.eyJi.c2ln", "eyJ1.eyJ1.dXNy"


@pytest.fixture
def sent(monkeypatch):
    """Requests the clients send; every pool they open must be HTTP/1.1."""
    requests, real = [], httpx.Client

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/auth/v1/user":
            return httpx.Response(200, json={"id": "u1", "aud": "a", "app_metadata": {}, "user_metadata": {}, "created_at": "2026-01-01T00:00:00Z"})
        if request.url.path.startswith("/storage/"):
            return httpx.Response(200, json={"Key": "content-images/a.jpg", "Id": "1"})
        return httpx.Response(200, json=[{"id": 1}])

    def client(**kw):
        assert kw.pop("http2") is False
        assert kw["timeout"] == 120          # httpx's own default is 5 s
        return real(transport=httpx.MockTransport(answer), **kw)
    monkeypatch.setattr(sc.httpx, "Client", client)
    monkeypatch.setattr(sc, "SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setattr(sc, "SUPABASE_SERVICE_KEY", KEY)
    monkeypatch.setattr(sc, "_client", None)
    monkeypatch.setattr(sc, "_auth_client", None)
    return requests


def test_database_requests_carry_the_service_key(sent):
    sb = sc.get_supabase()
    assert sb.table("articles").select("id").eq("id", 1).execute().data == [{"id": 1}]
    sb.table("app_state").upsert({"key": "k", "value": {}}, on_conflict="key").execute()
    read, write = sent
    assert str(read.url) == "https://project.supabase.co/rest/v1/articles?select=id&id=eq.1"
    assert write.method == "POST" and "resolution=merge-duplicates" in write.headers["prefer"]
    for r in sent:
        assert r.headers["apikey"] == KEY and r.headers["authorization"] == f"Bearer {KEY}"


def test_storage_upload(sent):
    sc.get_supabase().storage.from_("content-images").upload("a.jpg", b"jpeg", {"content-type": "image/jpeg"})
    [r] = sent
    assert r.url.path == "/storage/v1/object/content-images/a.jpg" and b"jpeg" in r.content
    assert r.headers["apikey"] == KEY and r.headers["authorization"] == f"Bearer {KEY}"


def test_token_check_sends_the_users_token_and_leaves_the_database_client_alone(sent):
    assert sc.get_auth_client().auth.get_user(USER_JWT).user.id == "u1"
    sc.get_supabase().table("articles").select("id").execute()
    check, read = sent
    assert check.url.path == "/auth/v1/user" and check.headers["authorization"] == f"Bearer {USER_JWT}"
    assert read.headers["authorization"] == f"Bearer {KEY}"
    assert sc.new_auth_client() is not sc.new_auth_client()
