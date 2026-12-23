"""The message itself: text, subject, attached photo. No network."""

import base64
from contextlib import contextmanager

import pytest

import mailer

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def sent(monkeypatch):
    out = []

    class SMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): out.append(msg)
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    monkeypatch.setattr(mailer.smtplib, "SMTP", SMTP)
    return out


def test_photo_is_a_file(sent):
    assert mailer.send_text("a@b.c", "Статья\nвыйдет", "Текст", (PNG, "png"))
    text, photo = sent[0].get_payload()
    assert sent[0]["Subject"] == "Статья выйдет" and text.get_payload(decode=True).decode() == "Текст"
    assert photo.get_content_type() == "image/png" and photo.get_filename() == "photo.png"
    assert photo.get_content_disposition() == "attachment" and photo.get_payload(decode=True) == PNG


def test_no_photo_no_attachment(sent):
    assert mailer.send_text("a@b.c", "s", "Текст") and len(sent[0].get_payload()) == 1


def test_not_configured_or_broken_server_is_false(monkeypatch, sent):
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert mailer.send_text("a@b.c", "s", "t") is False
    monkeypatch.delenv("SMTP_PASSWORD")
    assert mailer.send_text("a@b.c", "s", "t") is False


@pytest.mark.parametrize("kind,data,ok", [
    ("image/jpeg", b"x" * 10, True), ("image/webp; q=1", b"x", True), ("text/html", b"<html>", False),
    ("image/jpeg", b"", False), ("image/jpeg", b"x" * (mailer.MAX_IMAGE + 1), False)])
def test_fetch_image(monkeypatch, kind, data, ok):
    class Response:
        headers = {"Content-Type": kind}
        def raise_for_status(self): pass
        def iter_content(self, n): return (data[i:i + n] for i in range(0, len(data), n))

    @contextmanager
    def get(url, **k):
        yield Response()
    monkeypatch.setattr(mailer.requests, "get", get)
    got = mailer.fetch_image("https://x/y")
    assert (got is not None) is ok and (not ok or got[0] == data)
