"""
Николай's articles: what to write about, by which rules, and with which real bottles.

Until 2026-12-23 the prompt only said "write about some wine topic, don't repeat old
ones". The model walked through grapes and regions (29 of 40 articles), didn't know the
date (a summer barbecue piece on 20 December) and guessed prices. Reader stats then:
articles that start from a situation were opened by ~10 people in their first week, the
others of the same months by ~5.

So now the code picks the topic, not the model:
- an occasion from the Spanish calendar when one is near (OCCASIONS), else
- an everyday situation not used lately (EVERYDAY), or the admin's own words.
The prompt carries the publication date, what was read most and least, and a shortlist
from today's catalogue. The model may name a specific bottle only as a tag, {{W07}};
name, store and price are filled in here, so they can't be made up.

A reply is checked (find_problems) and asked for again with the list of problems.
What is still wrong after the last attempt goes to the caller as `warnings`;
the autopilot doesn't publish an article with warnings by itself.
"""

import asyncio
import logging
import random
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import prices
from price_alerts import STORE_NAMES as ALL_STORE_NAMES, _VOLUME_RE, _tidy, format_price

logger = logging.getLogger(__name__)

MADRID = ZoneInfo("Europe/Madrid")

# The stores the apps show (price_alerts also knows DIA and Alcampo, which they don't).
STORE_NAMES = {s: ALL_STORE_NAMES[s] for s in ("consum", "mercadona", "masymas", "condis", "froiz", "hiperber")}

TITLE_MAX = 65           # the prompt asks for 60
PUSH_TITLE_MAX = 42      # the prompt asks for 38; phones cut longer ones
PUSH_BODY_MAX = 130      # the prompt asks for 110
WORDS_MIN, WORDS_MAX = 280, 620
MIN_BOTTLES = 2
ATTEMPTS = 3
REUSE_AFTER_DAYS = 300   # an occasion comes back next year, an everyday topic after a while
SHORTLIST_SIZE = 48


# --- topics ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Topic:
    key: str
    brief: str                                   # the scene, for the model (Russian)
    types: tuple = ()                            # wine types for the shortlist; () = all
    price: tuple = (2.5, 12.0)
    months: tuple = ()                           # everyday topics: months it makes sense in
    window: Optional[Callable[[int], tuple]] = None   # occasions: year -> (first, last) publication day
    alcohol_free: bool = False                   # the shortlist is 0,0 wines only


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (a + 11 * h) // 319
    r = (2 * e + 2 * i - k - h + m + 32) % 7
    month = (h - m + r + 90) // 25
    return date(year, month, (h - m + r + month + 19) % 32)


def _days(m1: int, d1: int, m2: int, d2: int):
    return lambda year: (date(year, m1, d1), date(year, m2, d2))


def _before_easter(first: int, last: int):
    return lambda year: (easter(year) - timedelta(days=first), easter(year) - timedelta(days=last))


def _before_mothers_day(year: int) -> tuple:
    first = date(year, 5, 1)
    sunday = first + timedelta(days=(6 - first.weekday()) % 7)    # first Sunday of May in Spain
    return sunday - timedelta(days=10), sunday - timedelta(days=2)


# A window is when publishing is still useful: people need time to go and buy the bottle.
OCCASIONS = [
    Topic("new_year", "Новогодняя ночь в Испании: 12 виноградин под бой часов, кава, на столе оливье, "
          "хамон и морепродукты. Что купить заранее, чтобы хватило всем и не было стыдно.",
          ("cava", "blanco", "tinto"), (3, 14), window=_days(12, 22, 12, 29)),
    # A Thursday slot can fall on the 30th or 31st itself, when shopping ahead is over.
    Topic("new_year_eve", "Последний день года: до полуночи считаные часы, а бутылки ещё нет. 31 декабря супермаркеты "
          "закрываются раньше обычного, 1 января почти все закрыты. Что взять за один быстрый заход: к полуночи, "
          "к столу и на ленивый обед 1 января из остатков. Как охладить бутылку за полчаса. Часов закрытия не называй, "
          "посоветуй проверить свой магазин. Рассказ про 12 виноградин и подбор вина к оливье не повторяй: "
          "об этом была статья неделю назад.",
          ("cava", "blanco", "tinto"), (3, 14), window=_days(12, 30, 12, 31)),
    Topic("reyes", "Канун и утро Трёх королей (5–6 января): роскон-де-Рейес на столе, дети с подарками. "
          "Чем запить сладкое кольцо со сливками, кроме какао.",
          ("cava", "blanco", "rosado"), (2.5, 12), window=lambda y: (date(y, 12, 30), date(y + 1, 1, 4))),
    Topic("january_budget", "Январь, «cuesta de enero»: после праздников денег мало, а хорошего вина к ужину "
          "всё равно хочется. Что достойного стоит до 4 евро.",
          (), (1.8, 4.2), window=_days(1, 7, 1, 27)),
    Topic("valentine", "Ужин на двоих дома 14 февраля вместо переполненного ресторана.",
          ("cava", "rosado", "tinto"), (4, 14), window=_days(2, 4, 2, 12)),
    Topic("calcots", "Сезон кальсотов: зовут на calçotada, руки в саже, лук макают в ромеско. Какую бутылку взять с собой.",
          ("tinto", "rosado", "cava"), (3, 10), window=_days(1, 28, 3, 6)),
    Topic("fallas", "Фальяс в Валенсии: паэлья на улице, буньюэлос с тыквой, гости приехали посмотреть. Что поставить на стол.",
          ("blanco", "rosado", "cava"), (3, 10), window=_days(3, 7, 3, 16)),
    Topic("semana_santa", "Страстная неделя: треска, постный потахе с нутом, торрихас. Что налить к рыбе и к сладкому.",
          ("blanco", "rosado", "cava"), (3, 11), window=_before_easter(14, 4)),
    Topic("mothers_day", "День матери в Испании (первое воскресенье мая): семейный обед и бутылка, которую не стыдно подарить.",
          ("cava", "blanco", "rosado"), (5, 15), window=_before_mothers_day),
    Topic("first_heat", "Первая настоящая жара: +30, тяжёлое красное не лезет. Что пить холодным.",
          ("blanco", "rosado", "cava"), (2.5, 9), window=_days(6, 1, 6, 11)),
    Topic("san_juan", "Ночь Сан-Хуан: костры и ужин на пляже. Что взять, если нет ни стола, ни бокалов, ни штопора.",
          ("rosado", "blanco", "cava"), (2.5, 9), window=_days(6, 12, 6, 21)),
    Topic("terrace_bbq", "Июль, мангал на террасе: мясо, колбаски, овощи, жара. Что не потеряется рядом с дымом.",
          ("tinto", "rosado"), (3, 10), window=_days(7, 1, 7, 28)),
    Topic("holiday_flat", "Август, съёмная квартира у моря: маленький холодильник, нет бокалов и штопора, рядом один супермаркет.",
          ("blanco", "rosado", "cava"), (2.5, 8), window=_days(8, 1, 8, 24)),
    Topic("back_from_holiday", "Сентябрь, отпуск кончился: первые будничные ужины и желание, чтобы вечер был хоть немного как в отпуске.",
          (), (2.5, 8), window=_days(9, 1, 9, 14)),
    Topic("mushrooms", "Октябрь, грибной сезон: на прилавках setas и níscalos. Что открыть к жареным грибам.",
          ("tinto", "blanco"), (3, 11), window=_days(10, 1, 10, 21)),
    Topic("castanyada", "Конец октября: каштаны, панельетс, вечер всех святых. Что налить к каштанам и марципану.",
          ("blanco", "cava", "tinto"), (3, 12), window=_days(10, 22, 10, 30)),
    Topic("first_cold", "Первые холодные вечера в испанской квартире без отопления: густой суп, косидо, плед.",
          ("tinto",), (3, 10), window=_days(11, 10, 11, 28)),
    Topic("gift_bottle", "Декабрь: нужна бутылка в подарок коллеге, соседу или хозяйке квартиры. Что взять, если сам не разбираешься.",
          ("tinto", "cava", "blanco"), (7, 20), window=_days(12, 1, 12, 9)),
    Topic("christmas", "Рождественский ужин и обед 24–25 декабря: много блюд, разные вкусы, большая компания.",
          (), (4, 16), window=_days(12, 10, 12, 21)),
]

EVERYDAY = [
    Topic("guests_in_an_hour", "Гости будут через час, а в доме ни одной бутылки. Быстрый план у полки супермаркета."),
    Topic("invited_to_dinner", "Позвали на ужин к малознакомым людям, меню неизвестно. Какую бутылку принести.", (), (5, 13)),
    Topic("different_tastes", "За столом один любит красное, другой только белое, третий просит полусладкое. Как купить одну-две бутылки и никого не обидеть."),
    Topic("dry_is_sour", "Сухое кажется кислым, а нравится полусладкое. Что искать на испанской полке, чтобы понравилось сразу."),
    Topic("no_corkscrew", "Дома нет штопора. Какие вина с винтовой крышкой или пробкой, которую открывают рукой, стоит брать и как их узнать."),
    Topic("pizza_series", "Вечер пятницы: пицца, сериал, готовить не хочется.", ("tinto", "rosado"), (2.5, 8)),
    Topic("sushi_takeaway", "Заказали суши или воки на дом. Чем их запить, кроме пива.", ("blanco", "cava", "rosado"), (3, 10)),
    Topic("sunday_paella", "Воскресная паэлья: с курицей и кроликом или с морепродуктами. Почему к ним нужны разные бутылки.", ("blanco", "rosado", "tinto"), (3, 10)),
    Topic("tortilla_dinner", "Ужин за пять минут: готовая тортилья из супермаркета, салат, хлеб.", (), (2.5, 7)),
    Topic("roast_chicken", "По дороге домой купили жареную курицу (pollo asado). Какую бутылку захватить на той же кассе.", (), (2.5, 8)),
    Topic("jamon_evening", "Нарезка хамона, оливки, сыр, хлеб с помидором. Вечер без плиты.", (), (3, 11)),
    Topic("steak_night", "Купили хороший стейк. Как не испортить его случайной бутылкой.", ("tinto",), (4, 13)),
    Topic("burger_night", "Бургеры дома: котлета, сыр, соус, картошка.", ("tinto", "rosado"), (2.5, 8)),
    Topic("spicy_food", "Острый ужин: карри, кебаб, тайское, мексиканское. Почему с красным он жжёт сильнее и что налить вместо.", ("blanco", "rosado", "cava"), (3, 10)),
    Topic("home_food", "Соскучились по своей кухне: борщ, пельмени, котлеты, голубцы. Какое испанское вино к ним подойдёт.", (), (2.5, 9)),
    Topic("herring_salads", "На столе сельдь, оливье, винегрет, холодец. Испанская полка для совсем не испанской закуски.", ("cava", "blanco", "rosado"), (3, 10)),
    Topic("soup_evening", "Холодный вечер и тарелка горячего супа.", ("tinto", "rosado"), (2.5, 8), (1, 2, 3, 11, 12)),
    Topic("fried_fish", "Жареная рыба, кальмары, крокеты. Почему сюда просится что-то с пузырьками.", ("cava", "blanco"), (2.8, 10)),
    Topic("chocolate_dessert", "Торт, шоколад, день рождения. Почему сухое красное к сладкому не дружит и что взять вместо.", ("cava", "blanco", "rosado"), (2.8, 12)),
    Topic("under_four_euros", "Хорошее вино до 4 евро: как отличить честную бутылку от случайной.", (), (1.8, 4.2)),
    Topic("step_up", "Обычно берёте за 4–5 евро и хотите попробовать получше. Что меняется, если доплатить до 8–12.", (), (7.5, 13)),
    Topic("promo_shelf", "Жёлтые ценники и «2ª unidad -70%»: когда скидка на вино настоящая, а когда нет.", (), (2.5, 12)),
    Topic("bad_bottle", "Открыли бутылку, а вино не понравилось. Не выливать: тинто-де-верано, маринад, соус.", (), (1.8, 5)),
    Topic("party_of_ten", "Десять человек в гостях. Сколько бутылок купить, каких и как не разориться.", (), (2.5, 7)),
    Topic("driving_guest", "Кто-то за рулём, кто-то не пьёт. Как не оставить их с кока-колой: вина 0,0, мосто, что ещё есть на полке.",
          (), (1.5, 9), alcohol_free=True),
    Topic("ask_in_spanish", "Как спросить вино по-испански в магазине или баре: десять коротких фраз, которые выручают."),
    Topic("menu_del_dia", "Меню дель диа и «вино дома»: что приносят в кувшине и как заказать лучше за те же деньги.", (), (2.5, 7)),
    Topic("shelf_in_30_seconds", "Полка на сто бутылок и тридцать секунд времени. На какие три слова смотреть.", (), (2.8, 9)),
    Topic("picnic", "Пикник в парке или в горах: сумка-холодильник, пластиковые стаканы, бутерброды.", ("rosado", "blanco", "cava"), (2.5, 8), (4, 5, 6, 9, 10)),
    Topic("salad_dinner", "Жарко, на ужин салат и холодный суп гаспачо.", ("blanco", "rosado"), (2.5, 8), (6, 7, 8, 9)),
    Topic("one_glass", "Живёте вдвоём или один, целая бутылка многовато. Маленькие форматы и как сохранить открытую."),
]
TOPICS = {t.key: t for t in OCCASIONS + EVERYDAY}


def custom_topic(text: str) -> Topic:
    return Topic("custom", " ".join(text.split())[:500])


def open_occasions(day: date) -> list[Topic]:
    """Occasions worth publishing about on `day`, the one that ends first goes first."""
    found = []
    for t in OCCASIONS:
        for year in (day.year - 1, day.year):       # a window may run over New Year
            first, last = t.window(year)
            if first <= day <= last:
                found.append((last, t))
    return [t for _, t in sorted(found, key=lambda x: x[0])]


def pick_topic(day: date, history: list[dict], rng: random.Random | None = None) -> Topic:
    """The topic for an article that comes out on `day`. `history`: [{"topic", "date"}]."""
    used = {}
    for h in history or []:
        try:
            used[h["topic"]] = max(used.get(h["topic"], date.min), date.fromisoformat(h["date"][:10]))
        except (KeyError, TypeError, ValueError):
            continue
    fresh = lambda t: t.key not in used or (day - used[t.key]).days >= REUSE_AFTER_DAYS
    for t in open_occasions(day):
        if fresh(t):
            return t
    in_season = [t for t in EVERYDAY if not t.months or day.month in t.months]
    unused = [t for t in in_season if fresh(t)]
    if unused:
        return (rng or random).choice(unused)
    return min(in_season, key=lambda t: used[t.key])


# --- bottles --------------------------------------------------------------------------------

_NOT_A_BOTTLE = re.compile(r"\b(brik|brick|garrafa|bag|box|pack|lata|estuche|lote|benjam[ií]n|magnum)\b", re.I)
_ALCOHOL_FREE = re.compile(r"\b0[,.]0\b|sin alcohol|desalcoholizad", re.I)
_LEADING_VINO = re.compile(r"^vino\s+(?:(?:tinto|blanco|rosado)\s+)?", re.I)


def effective_price(w) -> float:
    return w.discount_price or w.price


def wine_label(w) -> str:
    """'Viña Pomal Crianza D.O. Rioja': brand first, that's what one looks for on the shelf."""
    name = _LEADING_VINO.sub("", _VOLUME_RE.sub("", _tidy(w.name)).strip() + " ").strip()
    brand = _tidy(w.brand)
    if brand.lower() == "sin marca":          # Condis: "no brand"
        brand = ""
    if brand and brand.lower() not in name.lower():
        name = f"{brand} {name or (w.wine_type or '').capitalize()}".strip()
    name = (name[:1].upper() + name[1:]).replace("*", "").replace("[", "(").replace("]", ")")
    return name if len(name) <= 60 else name[:60].rsplit(" ", 1)[0]


def _is_full_bottle(w) -> bool:
    if _NOT_A_BOTTLE.search(w.name or ""):
        return False
    if not w.price_per_liter:
        return True
    # some stores compute the price per litre from the promo price, some from the full one
    return any(0.7 <= p / w.price_per_liter <= 0.8 for p in (w.price, effective_price(w)))


def shortlist(wines: list, topic: Topic, rng: random.Random | None = None) -> dict[str, object]:
    """{"W01": wine, ...}: bottles for the model to choose from, spread over stores and types."""
    rng = rng or random
    low, high = topic.price
    groups = defaultdict(list)
    for w in wines:
        if (w.store in STORE_NAMES and w.wine_type and (not topic.types or w.wine_type in topic.types)
                and low <= effective_price(w) <= high and _is_full_bottle(w)
                and bool(_ALCOHOL_FREE.search(w.name or "")) == topic.alcohol_free):
            groups[(w.wine_type, w.store)].append(w)
    for g in groups.values():
        rng.shuffle(g)
    picked = []
    while len(picked) < SHORTLIST_SIZE and any(groups.values()):
        for key in sorted(groups):
            if groups[key] and len(picked) < SHORTLIST_SIZE:
                picked.append(groups[key].pop())
    return {f"W{i:02d}": w for i, w in enumerate(picked, 1)}


def _shortlist_text(bottles: dict) -> str:
    return "\n".join(
        f"{tag} | {w.wine_type} | {format_price(effective_price(w), 'ru')} € | "
        f"{STORE_NAMES[w.store]} | {wine_label(w)}" + (f" | {w.region}" if w.region else "")
        for tag, w in bottles.items())


_TAG = re.compile(r"\*{0,2}\{\{\s*(W\d+)\s*\}\}\*{0,2}")


def fill_bottles(body: str, bottles: dict) -> str:
    """{{W07}} -> **Viña Pomal Crianza D.O. Rioja** (Consum, 5,95 €)."""
    def one(m):
        w = bottles.get(m.group(1))
        if w is None:
            return ""
        promo = " по акции" if w.discount_price and w.discount_price < w.price else ""
        return f"**{wine_label(w)}** ({STORE_NAMES[w.store]}, {format_price(effective_price(w), 'ru')} €{promo})"
    return _TAG.sub(one, body)


# --- what people read -----------------------------------------------------------------------

def _parse(ts) -> datetime:
    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def rank_by_readers(articles: list[dict], views: list[dict], now: datetime, recent: int = 26) -> list[tuple[int, str]]:
    """[(unique readers in the week after the first view, title)], most read first.
    Total views would favour old articles. Only finished weeks, only the last `recent` articles."""
    seen = defaultdict(list)
    for v in views:
        if v.get("device_id") and v.get("viewed_at"):
            seen[v["article_id"]].append((_parse(v["viewed_at"]), v["device_id"]))
    ranked = []
    for a in sorted(articles, key=lambda a: str(a.get("created_at")), reverse=True)[:recent]:
        rows = seen.get(a["id"])
        if not rows:
            continue
        first = min(t for t, _ in rows)
        if now - first < timedelta(days=7):
            continue
        ranked.append((len({d for t, d in rows if t < first + timedelta(days=7)}), a["title"]))
    return sorted(ranked, key=lambda x: -x[0])


# --- prompt ---------------------------------------------------------------------------------

_MONTHS = ("января февраля марта апреля мая июня июля августа сентября октября ноября декабря").split()
_WEEKDAYS = ("понедельник вторник среда четверг пятница суббота воскресенье").split()
_SEASONS = {12: "зима", 1: "зима", 2: "зима", 3: "весна", 4: "весна", 5: "весна",
            6: "лето", 7: "лето", 8: "лето", 9: "ранняя осень, ещё тепло", 10: "осень", 11: "осень"}


def ru_date(d: date) -> str:
    return f"{d.day} {_MONTHS[d.month - 1]}"


def build_prompt(topic: Topic, day: date, bottles: dict, titles: list[str],
                 ranked: list[tuple[int, str]], problems: list[str] | None = None) -> str:
    stores = ", ".join(STORE_NAMES.values())
    if bottles:
        bottle_rules = f"""Бутылки. Ниже вина, которые сегодня есть в каталоге. Выбери из них 3–4 самые подходящие к ситуации, из разных магазинов, не самые дорогие.
- Называть конкретную бутылку можно ТОЛЬКО меткой в двойных фигурных скобках: {{{{W07}}}}. Метка сама превратится в название, магазин и цену, поэтому рядом их не повторяй.
- Метка стоит в предложении как название: «Возьмите {{{{W07}}}}: оно мягкое и не спорит с соусом». Каждая метка один раз.
- Других марок и цен не придумывай. Общий бюджет («до 5 евро») назвать можно.
- О вине из метки говори только то, что следует из его типа, сорта, региона и выдержки. Не выдумывай наград, оценок и истории винодельни.

{_shortlist_text(bottles)}"""
    else:
        bottle_rules = ("Бутылки. Каталог сейчас недоступен: не называй конкретных марок и цен, "
                        "объясни, какие слова искать на этикетке.")

    stats = ""
    if len(ranked) >= 6:
        n = min(5, len(ranked) // 2)
        line = lambda r: f"- {r[1]} ({r[0]})"
        stats = ("\nЧто читали лучше всего (в скобках читатели за первую неделю):\n" + "\n".join(map(line, ranked[:n]))
                 + "\nЧто читали хуже всего:\n" + "\n".join(map(line, ranked[-n:])) + "\n")

    retry = ""
    if problems:
        retry = "\n\nПредыдущий вариант не прошёл проверку. Исправь:\n" + "\n".join(f"- {p}" for p in problems)

    return f"""Ты — Николай, AI-сомелье приложения Pomogaika. Оно помогает русскоязычным жителям Испании выбирать вино в супермаркетах ({stores}). Твои читатели не знатоки: они стоят у полки или готовят ужин и хотят быстро понять, что взять.

Напиши статью на русском языке. Она выйдет {ru_date(day)} {day.year} года ({_WEEKDAYS[day.weekday()]}, в Испании {_SEASONS[day.month]}).

СИТУАЦИЯ, о которой статья:
{topic.brief}

Заголовок:
- Начинается с ситуации читателя, а не с сорта, региона или слова «вино». Человек должен узнать в нём свой вечер.
- До 60 символов, одна мысль. Можно вопрос. Без двоеточия, если получается обойтись.
- Без штампов: «недооценённый», «забытый», «секрет», «открытие», «сокровище», «который покорит», «идеальный».
- Обещает ровно то, что есть в тексте. Без кликбейта.

Текст:
- 350–500 слов. Человек читает с телефона.
- Первые два предложения — сцена, без вступлений вроде «когда речь заходит о вине».
- Сразу после сцены короткий ответ: что купить, если некогда читать дальше. Потом объяснение почему.
- 3–4 подзаголовка (## ), каждый тоже про дело, а не «Введение» или «Заключение».
- Сорта и регионы называй только там, где они помогают выбрать. Испанские слова с этикетки давай с переводом.
- Конкретика вместо общих слов: сколько минут в холодильнике, сколько бутылок на компанию, какое слово искать.
- Простой живой язык, на «вы», без снобизма. Одна уместная шутка лучше трёх.
- Не пиши о событиях и погоде, которых не бывает в это время года.
- Вино — часть ужина: не призывай пить больше, не обещай пользы для здоровья, не советуй алкоголь тем, кто за рулём.
- Не упоминай, что ты ИИ, и не ссылайся на другие статьи.

{bottle_rules}

Пуш-уведомление о статье:
- Заголовок до 38 символов: сама ситуация, без слов «новая статья».
- Текст до 110 символов: что человек получит, если откроет. Без восклицаний и цен.
{stats}
Уже опубликовано (если есть похожая статья, возьми другой угол и другой заголовок):
{chr(10).join(f"- {t}" for t in titles) or "- пока ничего"}

Оформление: markdown, **жирный** для главного в абзаце (не чаще раза на абзац), пустая строка между абзацами и вокруг подзаголовков.

Ответь СТРОГО в таком формате, без пояснений до и после:
TITLE: заголовок статьи
PUSH_TITLE: заголовок пуша
PUSH: текст пуша
IMAGE: запрос для поиска фото на английском, 2–4 слова, сцена из статьи (например: friends dinner table wine)
BODY:
текст статьи{retry}"""


# --- reply ----------------------------------------------------------------------------------

@dataclass
class Draft:
    title: str = ""
    push_title: str = ""
    push: str = ""
    image: str = ""
    body: str = ""
    topic: str = ""
    warnings: list[str] = field(default_factory=list)


_FIELDS = {"TITLE:": "title", "PUSH_TITLE:": "push_title", "PUSH:": "push", "IMAGE:": "image"}


def parse_reply(text: str) -> Draft:
    draft, lines = Draft(), text.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("BODY:"):
            draft.body = "\n".join([line[5:]] + lines[i + 1:]).strip()
            break
        for prefix, name in _FIELDS.items():
            if line.startswith(prefix):
                setattr(draft, name, line[len(prefix):].strip().strip("«»\"*").strip())
    # CommonMark reads a single \n as a space, so every break becomes a paragraph break.
    draft.body = re.sub(r"\n+", "\n\n", draft.body).strip()
    return draft


_CLICHES = re.compile(r"недооцен|забыт|секрет|открытие|сокровищ|покорит|идеальн", re.I)
_MONEY = re.compile(r"\d+[,.]\d{1,2}\s?(?:€|евро)", re.I)


def find_problems(draft: Draft, bottles: dict) -> list[str]:
    """What is wrong with a reply, worded for the model (and for the admin's e-mail)."""
    out = []
    if not draft.title or not draft.body:
        return ["нет заголовка или текста: соблюдай формат ответа"]
    everything = "\n".join((draft.title, draft.push_title, draft.push, draft.body))
    if "\ufffd" in everything:
        out.append("в тексте битые символы")
    if len(draft.title) > TITLE_MAX:
        out.append(f"заголовок длиннее 60 символов (сейчас {len(draft.title)})")
    if m := _CLICHES.search(draft.title):
        out.append(f"штамп в заголовке: «{m.group(0)}…»")
    if not draft.push_title or len(draft.push_title) > PUSH_TITLE_MAX:
        out.append(f"заголовок пуша должен быть до 38 символов (сейчас {len(draft.push_title)})")
    if not draft.push or len(draft.push) > PUSH_BODY_MAX:
        out.append(f"текст пуша должен быть до 110 символов (сейчас {len(draft.push)})")
    words = len(re.findall(r"\w+", _TAG.sub("", draft.body)))
    if not WORDS_MIN <= words <= WORDS_MAX:
        out.append(f"объём должен быть 350–500 слов (сейчас {words})")
    if _TAG.search(draft.title + draft.push_title + draft.push):
        out.append("метка бутылки стоит в заголовке или пуше, она допустима только в тексте")
    tags = _TAG.findall(draft.body)
    unknown = sorted({t for t in tags if t not in bottles})
    if unknown:
        out.append(f"меток нет в списке: {', '.join(unknown)}")
    if bottles and len(set(tags) - set(unknown)) < MIN_BOTTLES:
        out.append("в тексте должно быть 3–4 бутылки из списка, метками вида {{W07}}")
    if "{{" in _TAG.sub("", draft.body):
        out.append("метка бутылки записана с ошибкой")
    if m := _MONEY.search(_TAG.sub("", draft.body)):
        out.append(f"цена не из каталога: «{m.group(0)}»")
    return out


# --- writing --------------------------------------------------------------------------------

async def compose(topic: Topic, day: date, bottles: dict, titles: list[str], ranked: list,
                  ask: Callable) -> Optional[Draft]:
    """Ask for the article up to ATTEMPTS times, keep the reply with the fewest problems.
    `ask(prompt)` returns the reply text, or None when the call failed. None = nothing usable."""
    best, problems = None, None
    for attempt in range(1, ATTEMPTS + 1):
        text = await ask(build_prompt(topic, day, bottles, titles, ranked, problems))
        if text is None:
            break
        draft = parse_reply(text)
        problems = draft.warnings = find_problems(draft, bottles)
        if draft.title and draft.body and (best is None or len(problems) < len(best.warnings)):
            best = draft
        if not problems:
            break
        logger.warning(f"Article '{topic.key}', attempt {attempt}: {problems}")
    if best is None:
        return None
    best.topic = topic.key
    has_bottles = bool(_TAG.search(best.body))
    best.body = fill_bottles(best.body, bottles)
    if has_bottles:
        best.body += f"\n\n*Цены в магазинах на {ru_date(datetime.now(MADRID).date())}, к вашему походу могли измениться.*"
    return best


async def catalogue_shortlist(topic: Topic) -> dict:
    try:
        wines, _ = await prices.current_catalogue(wait_fresh=True)
    except Exception as e:
        logger.error(f"Article: no catalogue, writing without bottles: {type(e).__name__}: {e}")
        return {}
    bottles = await asyncio.to_thread(shortlist, wines, topic)
    if len(bottles) < 6:
        logger.warning(f"Article '{topic.key}': only {len(bottles)} bottles fit, writing without them")
        return {}
    return bottles
