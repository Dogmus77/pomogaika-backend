"""Words in letters of the wrong alphabet: found, corrected, and nothing else touched. No network."""

import asyncio
import json

import pytest

import content_routes as cr
import proofread as pr
import translation as tr
from tests.fake_supabase import FakeSupabase

FOOTER = "\n\n---\n\n*Фота: [Mарк](https://www.pexels.com/@марк) / [Pexels](https://www.pexels.com/фота)*"


@pytest.fixture
def model(monkeypatch):
    """answers[fragment] = replacement; None instead of a dict = the request fails."""
    class Model:
        answers: dict = {}
        asked: list = []
    m = Model()
    m.answers, m.asked = {}, []

    async def structured_json(*, user, model, **kw):
        request = json.loads(user)
        m.asked.append((model, request))
        if m.answers is None:
            return None

        def answer(fragment):          # a list = different answers in turn
            a = m.answers.get(fragment, fragment)
            return a.pop(0) if isinstance(a, list) else a
        return {"items": [{"id": i["id"], "replacement": answer(i["fragment"])} for i in request["items"]]}
    monkeypatch.setattr(pr, "structured_json", structured_json)
    return m


def fix(text, lang, source=None):
    return asyncio.run(pr.fix_texts({"body": text}, lang, {"body": source} if source else None))["body"]


# --- finding (words from real articles) ---

@pytest.mark.parametrize("lang,text,found", [
    ("be", "вінаградзіны patrebны ўсім", ["patrebны"]),
    ("be", "Для поўначы возьмicie кава", ["возьмicie"]),
    ("be", "вазьмите бутэльку", ["вазьмите"]),
    ("uk", "сир напівтверdyй, Рекуенsaa", ["напівтверdyй", "Рекуенsaa"]),
    ("uk", "п'ють і їдять об'єднані, перебʼє, запам’ятайте", []),
    ("uk", "два таMasymas разом", ["таMasymas"]),
    ("ru", "креветки a la плancha", ["плancha"]),
    ("ru", "**Vallformosa Cava Proa Brut** (Condis, 5,29 €), DOCa Rioja", []),
    ("en", "a козий сыр pairing", ["козий сыр"]),
    ("es", "## Заключение\n\nEl vino", ["Заключение"]),
    ("es", "jamón, piñón, übrig, 3–4 °C", []),
    ("en", "[photo](https://site/фото) https://site/вино", []),
])
def test_find(lang, text, found):
    assert [f.text for f in pr.find_wrong(text, lang)] == found


def test_latin_word_is_suspicious_only_if_the_original_does_not_have_it():
    text = "talerka з аліўе, brut nature, Faustino"
    assert [(f.text, f.certain) for f in pr.find_wrong(text, "be", "тарелка с оливье, brut nature")] == [("talerka", False)]
    assert not pr.find_wrong(text, "be")
    assert pr.find_wrong("з винамі", "be")[0].certain         # Belarusian has no "и" at all
    assert not pr.find_wrong("добры rias baixas", "be", "хороший Rías Baixas")


# --- lookalike letters: no model needed ---

@pytest.mark.parametrize("lang,text,fixed", [
    ("be", "Танiны і вiно", "Танiны і вiно".replace("i", "і")),
    ("uk", "танíни, білe", "таніни, біле"),
    ("ru", "пататас браваc", "пататас бравас"),
    ("uk", "сорт Тempranillo", "сорт Tempranillo"),
    ("es", "сhorizo y queso", "chorizo y queso"),
])
def test_lookalikes_are_swapped_without_the_model(model, lang, text, fixed):
    assert fix(text, lang) == fixed and not model.asked and not pr.find_wrong(fixed, lang)


@pytest.mark.parametrize("word", ["возьмicie", "іCondis", "плancha", "Прioрат"])
def test_what_is_not_a_plain_lookalike_goes_to_the_model(model, word):
    fix(word, "uk")
    assert model.asked[0][1]["items"][0]["fragment"] == word


# --- the model's part ---

def test_model_corrects_in_place(model):
    model.answers = {"patrebны": "патрэбны", "talerka": "талерка"}
    text = "У руцэ talerka.\n\n**Сок** patrebны ўсім, patrebны!"
    assert fix(text, "be", "В руке тарелка") == "У руцэ талерка.\n\n**Сок** патрэбны ўсім, патрэбны!"
    (name, request), *more = model.asked
    assert more == [(name, request)] * 2 and name == "claude-sonnet-5-5" and request["original"] == "В руке тарелка" and request["language"].startswith("Belarusian")
    assert request["items"] == [{"id": 0, "fragment": "talerka", "surely_wrong": False, "context": text},
                                {"id": 1, "fragment": "patrebны", "surely_wrong": True, "context": text}]


def test_the_most_frequent_answer_wins(model):
    model.answers = {"винамі": ["відамі", "вінамі", "вінамі"], "цэнніки": ["цэн내кі", "цэннікі", "цэннікі"]}
    assert fix("з винамі, але цэнніки", "be") == "з вінамі, але цэннікі"


def test_letters_of_a_third_alphabet_are_wrong(model):
    assert [f.text for f in pr.find_wrong("але цэн내кі, ολα", "be")] == ["цэн내кі", "ολα"]
    model.answers = {"цэн내кі": "цэннікі"}
    assert fix("але цэн내кі", "be") == "але цэннікі"
    assert not pr.find_wrong("1ª y 2º año, 5 °C", "es")


def test_a_fragment_that_is_a_paragraph_comes_with_its_neighbours(model):
    model.answers = {"козий сыр": "goat cheese"}
    assert fix("- Jamón\n\nкозий сыр\n\nseafood", "en", "козий сыр") == "- Jamón\n\ngoat cheese\n\nseafood"
    assert model.asked[0][1]["items"][0]["context"].startswith("- Jamón")


def test_the_answer_must_not_repeat_the_word_next_to_it(model):
    model.answers = {"worthy": "з"}
    assert fix("складанейшае, з worthy арэхавымі", "be", "с ореховыми") == "складанейшае, з worthy арэхавымі"


def test_clean_text_costs_nothing(model):
    assert fix("Кава — іспанскае ігрыстае.", "be", "Кава") == "Кава — іспанскае ігрыстае." and not model.asked


def test_a_term_may_stay(model):
    assert fix("чарыса, chorizo", "be", "чорисо") == "чарыса, chorizo" and len(model.asked) == 3


@pytest.mark.parametrize("answer", ["patrebны", "патрebны", "", "нужны и щит", "**патрэбны**", "патрэбны\nўсім", "слова " * 20])
def test_unusable_answer_leaves_the_text_and_asks_the_other_model(model, answer):
    model.answers = {"patrebны": answer}
    assert fix("сок patrebны ўсім", "be") == "сок patrebны ўсім"
    assert [name for name, _ in model.asked] == ["claude-sonnet-5-5"] * 3 + [pr.HAIKU]


def test_failures_leave_the_text(model, monkeypatch):
    model.answers = None
    assert fix("сок patrebны, танiны", "be") == "сок patrebны, таніны"

    async def broken(**kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(pr, "structured_json", broken)
    assert fix("сок patrebны", "be") == "сок patrebны"


def test_links_are_never_touched(model):
    text = "вiно [тут](https://a.b/вiно) https://a.b/вiно"
    assert fix(text, "be") == "віно [тут](https://a.b/вiно) https://a.b/вiно"


def test_every_translation_goes_through_the_check(model, monkeypatch):
    async def translated(*, label, **kw):
        be = label.endswith("be")
        return {"title": "Танiны" if be else "T", "body": "patrebны" if be else "B"}
    monkeypatch.setattr(tr, "structured_json", translated)
    model.answers = {"patrebны": "патрэбны"}
    got = asyncio.run(tr.translate_article("Танины", "нужны", "ru"))
    assert got["be"] == {"title": "Таніны", "body": "патрэбны"} and got["en"] == {"title": "T", "body": "B"}
    assert len(model.asked) == 3


# --- texts already in the database ---

@pytest.fixture
def db(monkeypatch):
    db = FakeSupabase()
    for m in (pr, cr):
        monkeypatch.setattr(m, "get_supabase", lambda: db)
    db.table("articles").insert({
        "id": "a1", "title": "Оливье", "body": "нужны браваc", "language": "ru", "is_published": True,
        "refreshed_at": "then", "created_at": "2026-12-23",
        "translations": {"be": {"title": "Аліўе", "body": "patrebны" + FOOTER}, "en": {"title": "Olivier", "body": "Fine"}}}).execute()
    db.table("articles").insert({"id": "a2", "title": "Чистая", "body": "Текст", "language": "ru", "translations": None,
                                 "created_at": "2026-12-01"}).execute()
    db.table("experts").insert({"id": "e1", "name": "Николай", "bio": "Сомелье",
                                "translations": {"en": {"name": "Николай", "bio": "Sommelier"}, "be": {"bio": "Самелье"}}}).execute()
    db.log.clear()
    return db


def updates(db):
    return [e for e in db.log if e[1] == "update"]


def test_existing_texts_are_corrected_once(db, model):
    model.answers = {"patrebны": "патрэбны"}
    assert asyncio.run(pr.check_all()) == 1
    a = db.rows("articles")[0]
    assert a["body"] == "нужны бравас" and a["translations"]["be"] == {"title": "Аліўе", "body": "патрэбны" + FOOTER}
    assert a["translations"]["en"] == {"title": "Olivier", "body": "Fine"} and a["refreshed_at"] == "then" and a["is_published"]
    assert db.rows("experts")[0]["translations"]["en"] == {"name": "Николай", "bio": "Sommelier"}      # names are curated by hand
    state = pr._load_state()
    assert [(c["row"], c["lang"], c["old"], c["new"]) for c in state["changes"]] == [
        ("articles/a1", "ru", "браваc", "бравас"), ("articles/a1", "be", "patrebны", "патрэбны")]
    assert set(state["checked"]) == {"articles/a1", "articles/a2", "experts/e1"}
    asked, wrote = len(model.asked), len(updates(db))
    assert asyncio.run(pr.check_all()) == 0 and len(model.asked) == asked and len(updates(db)) == wrote


def test_an_edit_is_checked_again(db, model):
    asyncio.run(pr.check_all())
    db.rows("articles")[1]["body"] = "Новый текст, браваc"
    assert asyncio.run(pr.check_all()) == 1 and db.rows("articles")[1]["body"] == "Новый текст, бравас"


def test_new_rules_mean_a_new_check(db, model, monkeypatch):
    asyncio.run(pr.check_all())
    asked = len(model.asked)
    monkeypatch.setattr(pr, "RULES", pr.RULES + 1)
    asyncio.run(pr.check_all())
    assert len(model.asked) == 2 * asked


def test_model_down_means_another_try_next_time(db, model):
    model.answers = None
    asyncio.run(pr.check_all())
    assert db.rows("articles")[0]["body"] == "нужны бравас"
    assert "articles/a1" not in pr._load_state()["checked"]
    model.answers = {"patrebны": "патрэбны"}
    assert asyncio.run(pr.check_all()) == 1
    assert db.rows("articles")[0]["translations"]["be"]["body"].startswith("патрэбны")


def test_an_edit_made_during_the_check_wins(db, model, monkeypatch):
    real = pr._fix_row

    async def slow(row, names):
        done = await real(row, names)
        if row["id"] == "a1":
            db.rows("articles")[0]["title"] = "Правка владельца"
        return done
    model.answers = {"patrebны": "патрэбны"}
    monkeypatch.setattr(pr, "_fix_row", slow)
    assert asyncio.run(pr.check_all()) == 0
    a = db.rows("articles")[0]
    assert a["title"] == "Правка владельца" and a["body"] == "нужны браваc"
    monkeypatch.setattr(pr, "_fix_row", real)
    assert asyncio.run(pr.check_all()) == 1 and a["title"] == "Правка владельца" and a["body"] == "нужны бравас"


def test_one_broken_row_does_not_stop_the_rest(db, model, monkeypatch):
    real = pr._fix_row

    async def broken(row, names):
        if row["id"] == "a1":
            raise RuntimeError("boom")
        return await real(row, names)
    monkeypatch.setattr(pr, "_fix_row", broken)
    asyncio.run(pr.check_all())
    assert set(pr._load_state()["checked"]) == {"articles/a2", "experts/e1"}


def test_off_switch(monkeypatch):
    monkeypatch.setenv("TEXT_CHECK", "off")
    pr.start_text_check()
    assert pr._task is None
