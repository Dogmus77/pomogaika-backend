"""Translation of an article into the other languages: a language that fails is asked for again."""

import asyncio

import pytest

import translation as tr


@pytest.fixture
def model(monkeypatch):
    """fails[lang] = how many requests for this language fail before it works."""
    class Model:
        def __init__(self):
            self.fails, self.asked, self.pauses, self.fields, self.lazy = {}, [], [], [], ()
    m = Model()

    async def structured_json(*, label, schema, **kw):
        lang, names = label.split("->")[1], schema["required"]
        m.asked.append(lang)
        m.fields.append(names)
        if m.fails.get(lang, 0) > 0:
            m.fails[lang] -= 1
            return None
        full = {"title": f"T {lang}", "body": f"B {lang}"}
        # `lazy` languages: the title and an empty body whenever both are asked for at once
        return {n: "" if lang in m.lazy and n == "body" and len(names) > 1 else full[n] for n in names}

    async def sleep(seconds):
        m.pauses.append(seconds)
    monkeypatch.setattr(tr, "structured_json", structured_json)
    monkeypatch.setattr(tr.asyncio, "sleep", sleep)
    return m


def translate(body="Тело\n\n---\n\n*Фото: [P](u) / [Pexels](s)*"):
    return asyncio.run(tr.translate_article("Заголовок", body, "ru"))


def test_all_languages_at_the_first_try(model):
    assert set(translate()) == {"en", "es", "uk", "be"}
    assert len(model.asked) == 4 and not model.pauses


def test_only_the_failed_language_is_asked_again(model):
    model.fails = {"be": 1}
    got = translate()
    assert list(got) == ["en", "es", "uk", "be"] and model.asked[4:] == ["be", "be"] and model.pauses == [3]
    assert got["be"] == {"title": "T be", "body": "B be\n\n---\n\n*Фота: [P](u) / [Pexels](s)*"}


def test_a_language_that_keeps_failing_is_absent(model):
    model.fails = {"be": 99, "en": 2}          # en: the joint request, then the title alone
    assert set(translate()) == {"en", "es", "uk"}
    assert model.asked.count("be") == 5 and model.asked.count("en") == 5 and model.pauses == [3, 20]


def test_empty_body_is_asked_for_on_its_own(model):
    model.lazy = ("be",)
    got = translate()
    assert got["be"]["title"] == "T be" and got["be"]["body"].startswith("B be\n\n---")
    assert model.fields == [["title", "body"]] * 4 + [["title"], ["body"]] and model.pauses == [3]


def test_an_unexpected_error_counts_as_a_failure(model, monkeypatch):
    works, calls = tr.structured_json, []

    async def broken_once(**kw):
        calls.append(kw["label"])
        if len(calls) == 1:
            raise RuntimeError("boom")
        return await works(**kw)
    monkeypatch.setattr(tr, "structured_json", broken_once)
    assert set(translate()) == {"en", "es", "uk", "be"} and len(calls) == 6


def test_nothing_to_translate_is_not_retried(model):
    assert translate(body=" ") == {} and asyncio.run(tr.translate_push("", " ")) == {}
    assert not model.asked and not model.pauses
