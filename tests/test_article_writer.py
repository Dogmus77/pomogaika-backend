"""Николай's topics, bottle shortlist, tags, reply checks and the retry loop. No network."""

import asyncio
import random
from datetime import date, datetime, timedelta, timezone

import pytest

import article_writer as aw
from tests.prices_helpers import wine

D = date(2026, 12, 24)


def bottles():
    return {"W01": wine("consum_1", 7.95, 5.95, name="Vino Tinto Crianza D.O. Rioja", brand="VIÑA POMAL"),
            "W02": wine("mercadona_2", 3.4, name="Cava brut Señorío De Requena", brand="Señorío De Requena", wine_type="cava"),
            "W03": wine("condis_3", 5.99, name="VINO TORRE ORIA AUTOR GARNACHA 75 CL", brand="Sin Marca")}


def reply(title="Гости через час, а вина нет", push_title="Гости через час", push="Что схватить с полки за пять минут.",
          body=None, tags="{{W01}} и {{W02}}"):
    body = body if body is not None else f"Берите {tags}.\n\n" + "слово " * 400
    return f"TITLE: {title}\nPUSH_TITLE: {push_title}\nPUSH: {push}\nIMAGE: friends dinner wine\nBODY:\n{body}"


# --- topics ---

@pytest.mark.parametrize("year,day", [(2024, date(2024, 3, 31)), (2026, date(2026, 4, 5)),
                                      (2027, date(2027, 3, 28)), (2038, date(2038, 4, 25))])
def test_easter(year, day):
    assert aw.easter(year) == day


def test_mothers_day_window_ends_before_first_sunday_of_may():
    assert aw._before_mothers_day(2027) == (date(2027, 4, 22), date(2027, 4, 30))    # Sunday is 2 May


@pytest.mark.parametrize("day,key", [
    (date(2026, 12, 24), "new_year"), (date(2026, 12, 30), "new_year_eve"), (date(2026, 12, 31), "new_year_eve"), (date(2027, 1, 2), "reyes"),
    (date(2027, 1, 7), "january_budget"), (date(2027, 2, 11), "valentine"), (date(2027, 3, 18), "semana_santa"),
    (date(2027, 7, 8), "terrace_bbq")])
def test_occasion_by_date(day, key):
    assert aw.pick_topic(day, []).key == key


def test_no_barbecue_in_december():
    keys = {aw.pick_topic(D, [{"topic": "new_year", "date": "2026-12-22"}], random.Random(i)).key for i in range(200)}
    assert keys and not keys & {"terrace_bbq", "picnic", "salad_dinner", "new_year"}


def test_new_years_eve_comes_before_the_next_holiday():
    used = [{"topic": "new_year", "date": "2026-12-24"}, {"topic": "reyes", "date": "2026-12-31"}]
    assert aw.pick_topic(date(2026, 12, 31), used).key == "new_year_eve"
    assert aw.pick_topic(date(2026, 12, 31), used[:1] + [{"topic": "new_year_eve", "date": "2026-12-31"}]).key == "reyes"


def test_used_topics_come_back_only_after_a_while():
    history = [{"topic": t.key, "date": "2026-12-01"} for t in aw.OCCASIONS + aw.EVERYDAY if t.key != "steak_night"]
    assert aw.pick_topic(D, history).key == "steak_night"
    assert aw.pick_topic(date(2027, 12, 23), history).key == "new_year"      # next year's occasion
    # everything used: the oldest one, broken history rows are ignored
    history += [{"topic": "steak_night", "date": "2026-11-01"}, {"topic": None}, {}, {"topic": "x", "date": "?"}]
    assert aw.pick_topic(D, history).key == "steak_night"


def test_ten_months_of_thursdays_never_repeat():
    history, day = [], D
    for i in range(42):
        t = aw.pick_topic(day, history, random.Random(i))
        assert t.key not in {h["topic"] for h in history}
        history.append({"topic": t.key, "date": day.isoformat()})
        day += timedelta(days=7)


# --- bottles ---

def test_wine_label_puts_the_brand_first():
    b = bottles()
    assert aw.wine_label(b["W01"]) == "Viña Pomal Crianza D.O. Rioja"
    assert aw.wine_label(b["W02"]) == "Cava brut Señorío De Requena"
    assert aw.wine_label(b["W03"]) == "Torre Oria Autor Garnacha"
    assert aw.wine_label(wine("masymas_1", 1.2, name="Vino Rosado", brand="Castillo Lagomar", wine_type="rosado")) \
        == "Castillo Lagomar Rosado"


def test_shortlist_filters_and_spreads():
    wines = [wine(f"consum_{i}", 5, name=f"Vino Tinto {i}") for i in range(80)]
    wines += [wine(f"mercadona_{i}", 5, name=f"Vino Tinto {i}") for i in range(3)]
    wines += [wine("froiz_1", 5, name="Vino Don Simón brik 1 l"), wine("froiz_2", 90, name="Vino caro"),
              wine("froiz_3", 5, name="Vino Blanco", wine_type="blanco"), wine("froiz_4", 5, name="Vino 0,0 Alcohol"),
              wine("dia_1", 5, name="Vino Tinto DIA")]
    wines.append(wines[0].model_copy(update={"id": "consum_small", "price_per_liter": 25.0}))    # 0.2 l
    picked = aw.shortlist(wines, aw.TOPICS["steak_night"], random.Random(1))
    ids = {w.id for w in picked.values()}
    assert len(picked) == aw.SHORTLIST_SIZE and list(picked)[0] == "W01"
    assert {f"mercadona_{i}" for i in range(3)} <= ids
    assert not ids & {"froiz_1", "froiz_2", "froiz_3", "froiz_4", "dia_1", "consum_small"}
    free = aw.shortlist(wines, aw.TOPICS["driving_guest"], random.Random(1))
    assert [w.id for w in free.values()] == ["froiz_4"]


def test_tags_become_name_store_and_price():
    text = aw.fill_bottles("Возьмите {{W01}} или **{{ W02 }}**.", bottles())
    assert text == ("Возьмите **Viña Pomal Crianza D.O. Rioja** (Consum, 5,95 € по акции) "
                    "или **Cava brut Señorío De Requena** (Mercadona, 3,40 €).")


# --- what people read ---

def test_rank_counts_unique_readers_of_the_first_week():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    articles = [{"id": "a", "title": "A", "created_at": "2026-11-01"}, {"id": "b", "title": "B", "created_at": "2026-11-08"},
                {"id": "new", "title": "New", "created_at": "2026-12-18"}, {"id": "none", "title": "N", "created_at": "2026-11-02"}]
    v = lambda a, d, ts: {"article_id": a, "device_id": d, "viewed_at": ts}
    views = [v("a", "1", "2026-11-01T10:00:00+00:00"), v("a", "1", "2026-11-03T10:00:00.123+00:00"),
             v("a", "2", "2026-11-20T10:00:00+00:00"), v("a", None, "2026-11-01T11:00:00+00:00"),
             v("b", "1", "2026-11-08T10:00:00Z"), v("b", "2", "2026-11-09T10:00:00Z"),
             v("new", "1", "2026-12-18T10:00:00Z")]
    assert aw.rank_by_readers(articles, views, now) == [(2, "B"), (1, "A")]


# --- prompt and reply ---

def test_prompt_carries_date_topic_bottles_and_stats():
    ranked = [(18, "Рождество"), (12, "x"), (9, "y"), (5, "z"), (3, "w"), (2, "Рибейро")]
    p = aw.build_prompt(aw.TOPICS["new_year"], D, bottles(), ["Старая статья"], ranked)
    for part in ("24 декабря 2026", "четверг", "зима", "12 виноградин", "W01 | tinto | 5,95 € | Consum | Viña Pomal",
                 "{{W07}}", "Рождество (18)", "Рибейро (2)", "- Старая статья"):
        assert part in p
    assert "DIA" not in p and "не прошёл проверку" not in p
    assert "Каталог сейчас недоступен" in aw.build_prompt(aw.TOPICS["new_year"], D, {}, [], [])


def test_good_reply_passes():
    d = aw.parse_reply(reply())
    assert (d.title, d.push_title, d.image) == ("Гости через час, а вина нет", "Гости через час", "friends dinner wine")
    assert aw.find_problems(d, bottles()) == []


@pytest.mark.parametrize("kwargs,problem", [
    (dict(title="Вино " * 20), "заголовок длиннее"),
    (dict(title="Айрен: самый недооценённый сорт"), "штамп"),
    (dict(push_title=""), "заголовок пуша"),
    (dict(push="а" * 200), "текст пуша"),
    (dict(body="Берите {{W01}} и {{W02}}. Коротко."), "объём"),
    (dict(tags="{{W01}} и {{W99}}"), "меток нет в списке: W99"),
    (dict(tags="{{W01}}"), "3–4 бутылки"),
    (dict(tags="{{W01}}, {{W02}} и {{W3 }"), "записана с ошибкой"),
    (dict(tags="{{W01}}, {{W02}} и Marqués за 6,50 €"), "цена не из каталога"),
    (dict(push="Берите {{W01}}"), "в заголовке или пуше"),
    (dict(title="Гости и ол\ufffd\ufffdросо"), "битые символы"),
])
def test_bad_replies_are_caught(kwargs, problem):
    assert any(problem in p for p in aw.find_problems(aw.parse_reply(reply(**kwargs)), bottles()))


def test_reply_without_format_is_one_clear_problem():
    assert aw.find_problems(aw.parse_reply("Извините, вот статья"), bottles()) == \
        ["нет заголовка или текста: соблюдай формат ответа"]


# --- compose ---

def compose(replies, b=None):
    prompts, replies = [], iter(replies)

    async def ask(prompt):
        prompts.append(prompt)
        return next(replies)
    draft = asyncio.run(aw.compose(aw.TOPICS["new_year"], D, bottles() if b is None else b, [], [], ask))
    return draft, prompts


def test_compose_retries_with_the_problems_and_fills_bottles():
    draft, prompts = compose([reply(title="Забытый сорт"), reply()])
    assert len(prompts) == 2 and "штамп в заголовке" in prompts[1] and "штамп в заголовке" not in prompts[0]
    assert draft.warnings == [] and draft.topic == "new_year"
    assert "{{" not in draft.body and "(Consum, 5,95 € по акции)" in draft.body
    assert "Цены в магазинах на" in draft.body


def test_compose_keeps_the_least_bad_reply_with_its_warnings():
    draft, prompts = compose([reply(title="Забытый секрет " * 6), reply(title="Забытый сорт"), reply(title="Забытый", push="")])
    assert len(prompts) == aw.ATTEMPTS and draft.title == "Забытый сорт" and len(draft.warnings) == 1


def test_compose_gives_up_without_a_usable_reply():
    assert compose([None])[0] is None
    assert compose(["ерунда"] * 3)[0] is None


def test_compose_uses_the_first_reply_if_the_second_call_fails():
    assert compose([reply(title="Забытый сорт"), None])[0].title == "Забытый сорт"


def test_unknown_tag_never_reaches_readers():
    draft, _ = compose([reply(tags="{{W01}}, {{W02}} и {{W99}}")] * 3)
    assert draft.warnings and "W99" not in draft.body and "{{" not in draft.body
