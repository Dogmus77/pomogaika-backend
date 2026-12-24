"""
Weekly article on autopilot: Николай writes a draft, it comes out by itself in its slot.

Off until an admin switches it on (admin → Статьи → Автовыход). One slot a week,
Europe/Madrid. Two modes:
- review: the draft is ready a day before, the admin gets it by e-mail and can edit,
  skip or replace it; nobody objects, it comes out with a push;
- auto: the draft is written two hours before the slot and comes out unseen.
In both modes an article that failed the checks (article_writer.find_problems) is
held until an admin approves it: a push to everyone can't be taken back.

State lives in app_state, no table of its own:
- 'article_autopilot_settings': written only by the admin endpoints;
- 'article_autopilot': {"rev", "pending": {...}, "outbox": [[subject, body, photo URL]]}, this week's
  article and the mails about problems, kept until the mail server takes them;
- 'article_topics': {"history": [{"topic", "date"}]}, apart from `pending` because the
  admin's «Сгенерировать» writes it too.
Every change of `pending` is a compare-and-set on `rev`, so two processes during a
Render deploy can't both publish or both push. The push is at-most-once: it's marked as
started before it's sent, and a crash in between doesn't send it again.

pending.status:
  writing -> scheduled -> publishing -> published
             scheduled -> skipped (admin) | missed (server was down) | gone (draft deleted)
  writing -> held (failed checks, or nobody could have seen it) -> scheduled (admin approves)
  writing -> retry -> writing ... -> failed (three tries)
In review mode only an article with `seen` comes out by itself: its mail was delivered in
time, or an admin approved it. A slot that ends up without an article is reported
(unless the server was down for all of it, from the writing time on).
A rewrite keeps the article it replaces in pending.previous until the new one is ready,
so a failure or a restart half-way puts the old one back on schedule.
"""

import asyncio
import hashlib
import logging
import os
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

import article_writer
import mailer
from auth import AdminUser, require_admin
from push_notifications import send_push_async
from supabase_client import get_supabase
from translation import ALL_LANGUAGES, translate_article

logger = logging.getLogger(__name__)

MADRID = article_writer.MADRID
SETTINGS_KEY, STATE_KEY, TOPICS_KEY = "article_autopilot_settings", "article_autopilot", "article_topics"
CHECK_EVERY = 300                      # seconds between scheduler checks
LEAD = {"review": timedelta(hours=24), "auto": timedelta(hours=2)}
MIN_REVIEW = timedelta(hours=3)        # less than this left for a look -> doesn't come out by itself
MIN_GAP = timedelta(days=4)            # a new weekday must not bring two articles in one week
MAX_AGE = timedelta(days=8)            # an older draft quotes old prices -> a new one is written
MAX_DELAY = timedelta(hours=4)         # a slot missed by more is missed: no evening pushes
STALE = timedelta(minutes=30)          # 'writing'/'publishing' older than this died with its process
MAX_TRIES = 3
RETRY_AFTER = timedelta(minutes=20)
TOO_CLOSE = "до выхода осталось меньше трёх часов, посмотрите её сами"
NO_MAIL = "письмо отправить не удалось, а без вашего взгляда она не выйдет"
HISTORY = 120
OVER = ("published", "skipped", "missed", "gone", "failed")      # nothing more happens to it
ADMIN_URL = "https://pomogaika.info/admin/#/articles/"

# Thursday 15:00: with ~10 readers per article the numbers are thin, but articles that came
# out at 15-18 got the most readers on day one, and Thursday leaves time to shop for Friday.
DEFAULTS = {"enabled": False, "mode": "review", "weekday": 4, "hour": 15, "minute": 0,
            "push": True, "notify_email": None}


# --- time -----------------------------------------------------------------------------------

def next_slot(now: datetime, settings: dict) -> datetime:
    """The first weekly slot after `now` (Madrid wall-clock time)."""
    local = now.astimezone(MADRID)
    day = local.date() + timedelta(days=(settings["weekday"] - local.isoweekday()) % 7)
    at = time(settings["hour"], settings["minute"])
    slot = datetime.combine(day, at, MADRID)
    return slot if slot > now else datetime.combine(day + timedelta(days=7), at, MADRID)


def upcoming_slot(now: datetime, settings: dict, pending: Optional[dict]) -> datetime:
    """The slot the next article is for: skips the week that already had (or lost) its own."""
    slot = next_slot(now, settings)
    if pending and pending.get("status") in OVER:
        while slot - datetime.fromisoformat(pending["slot"]) < MIN_GAP:
            slot = next_slot(slot, settings)
    return slot


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- state ----------------------------------------------------------------------------------

def _read(key: str) -> dict:
    rows = get_supabase().table("app_state").select("value").eq("key", key).execute().data
    return (rows[0].get("value") if rows else None) or {}


def load_settings() -> dict:
    return {**DEFAULTS, **_read(SETTINGS_KEY)}


def load_state() -> dict:
    state = _read(STATE_KEY)
    if not state.get("rev"):
        get_supabase().table("app_state").upsert(
            {"key": STATE_KEY, "value": {"rev": "init", "pending": None}},
            on_conflict="key", ignore_duplicates=True).execute()
        state = _read(STATE_KEY)
    return state


def save_state(state: dict, **changes) -> Optional[dict]:
    """Write `changes` over `state` if nobody changed it since. None = somebody did."""
    new = {**state, **changes, "rev": uuid.uuid4().hex}
    done = get_supabase().table("app_state").update(
        {"value": new, "updated_at": _iso(_utcnow())}
    ).eq("key", STATE_KEY).eq("value->>rev", state["rev"]).execute().data
    return new if done else None


def update_pending(state: dict, **changes) -> Optional[dict]:
    return save_state(state, pending={**state["pending"], **changes})


def topic_history() -> list[dict]:
    """Topics already used. Only there to avoid repeats, so a failed read is not an error."""
    try:
        return _read(TOPICS_KEY).get("history") or []
    except Exception as e:
        logger.error(f"Autopilot: topic history not read: {type(e).__name__}: {e}")
        return []


def _outbox(state: dict, subject: str, body: str, image_url: Optional[str] = None) -> list:
    """The outbox with one more mail: saved together with the change it reports, so neither
    a restart nor a mail outage can swallow it. tick() sends it."""
    return (state.get("outbox") or [])[-9:] + [[subject, body, image_url]]


def remember_topic(topic: str, day: date) -> None:
    """Note a topic as used. Best effort, like topic_history."""
    try:
        history = (_read(TOPICS_KEY).get("history") or []) + [{"topic": topic, "date": day.isoformat()}]
        get_supabase().table("app_state").upsert(
            {"key": TOPICS_KEY, "value": {"history": history[-HISTORY:]}, "updated_at": _iso(_utcnow())},
            on_conflict="key").execute()
    except Exception as e:
        logger.error(f"Autopilot: topic '{topic}' not remembered: {type(e).__name__}: {e}")


def text_hash(article: dict) -> str:
    return hashlib.sha256(f"{article.get('title')}\n{article.get('body')}".encode()).hexdigest()[:16]


# --- writing the draft ------------------------------------------------------------------------

async def _write_draft(state: dict, settings: dict, slot: datetime, now: datetime, tries: int,
                       replacing: bool = False) -> str:
    """Claim the slot, write the draft, put it on schedule. `state` was read just now."""
    from content_routes import write_article     # content_routes imports nothing from here at load time

    pending = {"slot": _iso(slot), "publish_at": _iso(slot), "status": "writing",
               "started_at": _iso(now), "tries": tries}
    if replacing and state.get("pending"):
        pending["previous"] = {k: v for k, v in state["pending"].items() if k != "previous"}
    state = await asyncio.to_thread(save_state, state, pending=pending)
    if state is None:
        return "busy"

    day = slot.astimezone(MADRID).date()
    article = None
    try:
        article = await write_article(day=day, history=await asyncio.to_thread(topic_history))
    except Exception as e:
        logger.error(f"Autopilot: writing failed: {type(e).__name__}: {e}")
    if article is None:
        return await _writing_failed(state, settings)

    draft = article["draft"]
    await asyncio.to_thread(remember_topic, draft.topic, day)
    ready = {
        "slot": pending["slot"], "publish_at": pending["publish_at"], "tries": tries,
        "status": "scheduled", "warnings": [], "written_at": _iso(_utcnow()),
        "article_id": article["id"], "title": draft.title,
        "push_title": draft.push_title or draft.title[:article_writer.PUSH_TITLE_MAX],
        "push": draft.push or draft.title, "topic": draft.topic, "text_hash": text_hash(article),
        **({"status": "held", "warnings": draft.warnings} if draft.warnings else {}),
    }
    changes = {"outbox": _outbox(state, *_draft_mail(settings, ready, article))} if draft.warnings else {}
    saved = await asyncio.to_thread(save_state, state, pending=ready, **changes)
    if saved is None:
        # Took longer than STALE and another check moved on; the draft stays a plain draft.
        logger.warning("Autopilot: state changed while writing, draft left unscheduled")
        return "busy"
    if draft.warnings:
        return "held"
    if settings["mode"] == "review":
        return await _ask_for_review(saved, settings, _utcnow())
    return "scheduled"


async def _ask_for_review(state: dict, settings: dict, now: datetime) -> str:
    """Mail the scheduled draft to the admin. Only a delivered mail with time left to react
    makes silence a yes; otherwise the draft is held."""
    p = state["pending"]
    article = await asyncio.to_thread(_get_article, p["article_id"])
    if article is None:
        await asyncio.to_thread(update_pending, state, status="gone")
        return "gone"
    if datetime.fromisoformat(p["publish_at"]) - now < MIN_REVIEW:
        return await _hold(state, settings, TOO_CLOSE, article)
    if await _mail(settings, *_draft_mail(settings, p, article)):
        await asyncio.to_thread(update_pending, state, seen=True)
        return "scheduled"
    tries = p.get("mail_tries", 0) + 1
    if tries < MAX_TRIES:
        await asyncio.to_thread(update_pending, state, mail_tries=tries)      # again at the next check
        return "mail_retry"
    return await _hold(state, settings, NO_MAIL, article)


async def _hold(state: dict, settings: dict, reason: str, article: dict) -> str:
    p = {**state["pending"], "status": "held", "warnings": [reason]}
    saved = await asyncio.to_thread(save_state, state, pending=p, outbox=_outbox(state, *_draft_mail(settings, p, article)))
    return "held" if saved else "busy"


async def _writing_failed(state: dict, settings: dict) -> str:
    """The article couldn't be written, or its process died: retry, give up, or bring back
    the one it was to replace."""
    p = state["pending"]
    if old := p.get("previous"):
        fate = (f"Прежняя осталась в расписании и выйдет {_when(old['publish_at'])}. "
                "Если она не нужна, нажмите «Пропустить» на странице «Статьи»." if old["status"] == "scheduled"
                else "Прежняя осталась в черновиках, сама она не выйдет.")
        await asyncio.to_thread(save_state, state, pending={**old, "rewrite_failed": True}, outbox=_outbox(
            state, "Другая статья не написалась", f"{fate}\n\n{old['title']}\n{ADMIN_URL}{old['article_id']}"))
        return "rewrite_failed"
    if p.get("tries", 1) < MAX_TRIES and _utcnow() < datetime.fromisoformat(p["slot"]):
        await asyncio.to_thread(update_pending, state, status="retry", started_at=_iso(_utcnow()))
        return "retry"
    return await _give_up(state, settings, "Николай не смог написать статью.")


async def _give_up(state: dict, settings: dict, why: str, **pending) -> str:
    """This slot stays without an article. Never silently."""
    p = {**(pending or state["pending"]), "status": "failed"}
    await asyncio.to_thread(save_state, state, pending=p, outbox=_outbox(
        state, "На этой неделе статья сама не выйдет",
        f"{why} Слот был {_when(p['slot'])}, следующий будет через неделю.\n"
        "Если статья нужна сейчас, нажмите «Сгенерировать» на странице «Статьи» и опубликуйте её сами."))
    return "failed"


def _when(iso: str) -> str:
    dt = datetime.fromisoformat(iso).astimezone(MADRID)
    return f"{article_writer.ru_date(dt.date())} в {dt:%H:%M}"


LANG_RU = {"en": "английский", "es": "испанский", "ru": "русский", "uk": "украинский", "be": "белорусский"}


def _missing_languages(article: dict) -> list[str]:
    done = article.get("translations") or {}
    return [lang for lang in ALL_LANGUAGES if lang != article["language"] and lang not in done]


async def _mail(settings: dict, subject: str, body: str, image_url: Optional[str] = None) -> bool:
    if not settings.get("notify_email"):
        return False

    def send():
        image = mailer.fetch_image(image_url) if image_url else None
        # A photo that doesn't load must not hold up the mail: without it the article won't come out.
        lost = f"\n\nФото приложить не удалось, вот ссылка: {image_url}" if image_url and not image else ""
        return mailer.send_text(settings["notify_email"], subject, body + lost, image)
    return await asyncio.to_thread(send)


def _draft_mail(settings: dict, pending: dict, article: dict) -> tuple[str, str, Optional[str]]:
    """(subject, text, photo URL) about a draft that is on schedule or held."""
    when, link = _when(pending["publish_at"]), ADMIN_URL + pending["article_id"]
    if pending["status"] == "held":
        subject = f"Статья ждёт вашего решения: {pending['title']}"
        head = ("Сама эта статья НЕ выйдет:\n"
                + "\n".join(f"- {w}" for w in pending["warnings"])
                + "\n\nПосмотрите её и нажмите «Выпустить» на странице «Статьи».")
    else:
        subject = f"Статья выйдет {when}: {pending['title']}"
        head = (f"Если ничего не делать, статья выйдет {when} (Мадрид)"
                + (" вместе с пушем." if settings["push"] else ", без пуша.")
                + "\nПравки, сохранённые в админке до этого времени, попадут в статью."
                  "\nНе нравится: на странице «Статьи» есть «Пропустить» и «Написать другую».")
    if missing := _missing_languages(article):
        head += (f"\n\nНе хватает перевода: {', '.join(LANG_RU[lang] for lang in missing)}. Перед выходом сервер "
                 "попробует ещё раз. Если не получится, на этом языке покажется русский текст. "
                 "Запустить перевод самому: кнопка 🌐 на странице «Статьи».")
    text = re.sub(r"[*#]+ ?", "", article["body"])
    return (subject, f"{head}\n\nРедактировать: {link}\n\n"
                       f"Пуш: {pending['push_title']}\n{pending['push']}\n\n{'-' * 40}\n\n"
                       f"{pending['title']}\n\n{text}", article.get("image_url"))


# --- publishing -------------------------------------------------------------------------------

def _get_article(article_id: str) -> Optional[dict]:
    rows = get_supabase().table("articles").select(
        "id, title, body, image_url, language, translations, is_published, created_at").eq("id", article_id).execute().data
    return rows[0] if rows else None


def _set_published(article_id: str, translations: Optional[dict]) -> bool:
    """False if the draft was deleted or published by hand in the meantime."""
    stamp = _iso(_utcnow())
    # The feed sorts by created_at and shows it as the date; refreshed_at drives "new".
    values = {"is_published": True, "created_at": stamp, "refreshed_at": stamp}
    if translations is not None:
        values["translations"] = translations
    return bool(get_supabase().table("articles").update(values)
                .eq("id", article_id).eq("is_published", False).execute().data)


async def _publish(state: dict, settings: dict, now: datetime) -> str:
    state = await asyncio.to_thread(update_pending, state, status="publishing", started_at=_iso(now))
    if state is None:
        return "busy"
    p = state["pending"]
    ours = False                       # published by us, now or before a crash
    known = p.get("text_hash")         # the text the translations belong to
    article = await asyncio.to_thread(_get_article, p["article_id"])
    for _ in range(4):
        if article is None:
            await asyncio.to_thread(update_pending, state, status="gone")
            return "gone"
        # Publishing sets created_at, so a value later than written_at (taken after the insert)
        # is ours. Publishing by hand leaves created_at alone.
        touched = article_writer._parse(article["created_at"]) > datetime.fromisoformat(p["written_at"])
        if article["is_published"]:
            ours = touched
            break
        if touched:            # we published it, crashed before the push, and an admin pulled it
            await asyncio.to_thread(update_pending, state, status="skipped")
            return "skipped"
        translations = None
        current = article.get("translations") or {}
        edited = text_hash(article) != known
        if edited or _missing_languages(article):
            # Saving a draft doesn't re-translate it, so an edit is still only in Russian.
            # A language that fails keeps its previous version, as everywhere else.
            translations = {**current, **await translate_article(article["title"], article["body"], article["language"])}
            known = text_hash(article)
            again = await asyncio.to_thread(_get_article, p["article_id"])      # that took a minute or two
            if again is None or again["is_published"] or text_hash(again) != known:
                article = again
                continue
        ours = await asyncio.to_thread(_set_published, article["id"], translations)
        if ours:
            logger.info(f"Autopilot: published '{article['title']}' ({article['id']})")
            break
        article = await asyncio.to_thread(_get_article, p["article_id"])
    else:
        raise RuntimeError("the draft keeps changing while it's being published")      # next try in STALE

    if not ours:
        # Published by hand before the slot: the push is then the admin's choice too.
        await asyncio.to_thread(update_pending, state, status="published", by_hand=True)
        return "published_by_hand"

    push = settings["push"] and not p.get("push_started")
    state = await asyncio.to_thread(update_pending, state, status="published", title=article["title"],
                                    published_at=_iso(_utcnow()), push_started=push or p.get("push_started", False))
    if state is None:
        return "published"          # someone else took over; not pushing twice matters more
    if push:
        try:
            result = await send_push_async(p["push_title"], p["push"],
                                           {"type": "article", "article_id": article["id"]})
        except Exception as e:
            logger.error(f"Autopilot: push failed: {type(e).__name__}: {e}")
            result = {"error": str(e)[:200]}
        await asyncio.to_thread(update_pending, state, push_result={
            k: result.get(k) for k in ("sent", "failed", "error") if result.get(k) is not None})
    return "published"


async def _miss(state: dict, settings: dict) -> str:
    """Too late for this slot: a push about dinner must not arrive at three in the morning."""
    p = state["pending"]
    article = await asyncio.to_thread(_get_article, p["article_id"])
    if article and article["is_published"]:
        await asyncio.to_thread(update_pending, state, status="published")      # out, only the push is lost
        return "published"
    await asyncio.to_thread(save_state, state, pending={**p, "status": "missed"}, outbox=_outbox(
        state, f"Статья не вышла: {p['title']}",
        "В назначенное время опубликовать её не получилось. Черновик цел, "
        "опубликуйте его сами: " + ADMIN_URL + p["article_id"]))
    return "missed"


# --- scheduler --------------------------------------------------------------------------------

_tick_lock = asyncio.Lock()


async def tick(now: Optional[datetime] = None) -> str:
    """One scheduler check. Returns what it did (for logs and tests)."""
    async with _tick_lock:
        now = now or _utcnow()
        settings = await asyncio.to_thread(load_settings)
        if not settings["enabled"]:
            return "off"
        state = await asyncio.to_thread(load_state)
        if state.get("outbox") and await _mail(settings, *state["outbox"][0]):
            state = await asyncio.to_thread(save_state, state, outbox=state["outbox"][1:])
            if state is None:
                return "busy"
        p = state.get("pending") or {}
        status = p.get("status")
        waited = now - datetime.fromisoformat(p["started_at"]) if p.get("started_at") else timedelta(0)

        if status in ("writing", "publishing") and waited < STALE:
            return "busy"
        if status == "scheduled" and settings["mode"] == "review" and not p.get("seen"):
            return await _ask_for_review(state, settings, now)      # mail lost in a restart, or it was auto mode
        if status in ("scheduled", "publishing"):
            late = now - datetime.fromisoformat(p["publish_at"])
            if late < timedelta(0):
                return "waiting"
            return await (_miss(state, settings) if late > MAX_DELAY else _publish(state, settings, now))
        if status == "writing":                      # its process died
            return await _writing_failed(state, settings)
        if status == "retry":
            if now >= datetime.fromisoformat(p["slot"]):
                return await _give_up(state, settings, "Николай не смог написать статью вовремя.")
            if waited < RETRY_AFTER:
                return "busy"

        if status == "published" and p.get("push_started") and not p.get("push_result") and waited >= STALE:
            # Died while sending. Some phones may have it, so it's not sent again; the card says so.
            await asyncio.to_thread(update_pending, state, push_result={
                "error": "сервер перезапустился во время отправки, часть устройств могла его не получить"})
            return "push_lost"

        slot = upcoming_slot(now, settings, p)
        same_slot = p.get("slot") == _iso(slot)
        if same_slot and status == "held":
            return "held"
        left = slot - now
        if left > LEAD[settings["mode"]]:
            return "waiting"
        if settings["mode"] == "review" and left < MIN_REVIEW and not same_slot:
            return await _give_up(state, settings, "До выхода меньше трёх часов, проверить статью вы бы не успели.",
                                  slot=_iso(slot), publish_at=_iso(slot))
        return await _write_draft(state, settings, slot, now, p.get("tries", 0) + 1 if same_slot else 1)


async def _loop() -> None:
    last = None
    while True:
        try:
            did = await tick()
            if did != last:
                logger.info(f"Autopilot: {did}")
                last = did
        except Exception as e:
            logger.error(f"Autopilot check failed: {type(e).__name__}: {e}")
        await asyncio.sleep(CHECK_EVERY)


_task: Optional[asyncio.Task] = None


def start_autopilot() -> None:
    """Hook for main's startup. ARTICLE_AUTOPILOT=off disables it (local runs)."""
    global _task
    if os.environ.get("ARTICLE_AUTOPILOT", "on").strip().lower() in ("off", "0", "false", "no"):
        logger.info("Article autopilot disabled by ARTICLE_AUTOPILOT")
        return
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())


# --- admin ------------------------------------------------------------------------------------
# Not under /admin/articles/: PUT /admin/articles/{article_id} would catch it.

admin_router = APIRouter(prefix="/admin/autopilot", tags=["admin"])
_background: set = set()


class SettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    mode: Optional[str] = Field(None, pattern="^(review|auto)$")
    weekday: Optional[int] = Field(None, ge=1, le=7)       # ISO: 1 = Monday
    hour: Optional[int] = Field(None, ge=8, le=21)         # a push goes out: no nights
    minute: Optional[int] = Field(None, ge=0, le=59)
    push: Optional[bool] = None
    notify_email: Optional[str] = Field(None, max_length=200)


def _overview(now: Optional[datetime] = None) -> dict:
    now = now or _utcnow()
    settings, state = load_settings(), load_state()
    slot = upcoming_slot(now, settings, state.get("pending"))
    pending = {k: v for k, v in (state.get("pending") or {}).items() if k not in ("text_hash", "previous")} or None
    nearest = article_writer.open_occasions(slot.astimezone(MADRID).date())
    return {
        "settings": settings,
        "pending": pending,
        "next_slot": _iso(slot),
        "draft_at": _iso(slot - LEAD[settings["mode"]]),
        "occasion": nearest[0].brief if nearest else None,
        "email_configured": mailer.configured(),
    }


@admin_router.get("")
async def get_autopilot(user: AdminUser = Depends(require_admin)):
    return await asyncio.to_thread(_overview)


@admin_router.put("")
async def set_autopilot(update: SettingsUpdate, user: AdminUser = Depends(require_admin)):
    def write():
        now = _utcnow()
        old = load_settings()
        settings = {**old, **update.model_dump(exclude_none=True)}
        settings["notify_email"] = (settings["notify_email"] or "").strip() or user.email
        if "@" not in settings["notify_email"]:
            raise HTTPException(status_code=422, detail="Проверьте адрес почты")
        state = load_state()
        p = state.get("pending") or {}
        moved = any(old[k] != settings[k] for k in ("weekday", "hour", "minute"))
        resumed = settings["enabled"] and not old["enabled"]
        if moved and p.get("status") in ("writing", "publishing") and \
                now - datetime.fromisoformat(p["started_at"]) < STALE:
            raise HTTPException(status_code=409, detail="Статья сейчас пишется или выходит, поменяйте время через несколько минут")
        # First the waiting article, then the settings: the other way round an old draft
        # could come out in between.
        if moved or resumed:
            pending = _reschedule(p, settings, now, moved)
            changes = {}
            if pending and pending.get("status") == "held" != p.get("status"):
                changes["outbox"] = _outbox(state, f"Статья ждёт вашего решения: {pending['title']}",
                                            f"Сама она не выйдет: {pending['warnings'][0]}.\n"
                                            f"Посмотрите её и нажмите «Выпустить» на странице «Статьи».\n{ADMIN_URL}{pending['article_id']}")
            if pending != p and save_state(state, pending=pending, **changes) is None:
                raise HTTPException(status_code=409, detail="Статус статьи изменился в этот момент, попробуйте ещё раз")
        get_supabase().table("app_state").upsert(
            {"key": SETTINGS_KEY, "value": settings, "updated_at": _iso(now)}, on_conflict="key").execute()
        return _overview(now)
    return await asyncio.to_thread(write)


def _reschedule(p: dict, settings: dict, now: datetime, moved: bool) -> Optional[dict]:
    """The waiting draft under new settings. None: it's off the schedule (the draft itself
    stays) and a new article will be written."""
    due = datetime.fromisoformat(p["publish_at"]) if p.get("publish_at") else None
    if p.get("status") == "held":
        if due <= now:
            return p                      # its week is over: it must not take up the next one too
        slot = _iso(next_slot(now, settings))
        return {**p, "slot": slot, "publish_at": slot}
    if p.get("status") != "scheduled":
        return p
    slot = next_slot(now, settings)
    if p.get("written_at") and slot - datetime.fromisoformat(p["written_at"]) > MAX_AGE:
        return None
    new = {**p, "slot": _iso(slot), "publish_at": _iso(slot)}
    if not moved and slot != due and slot - now < MIN_REVIEW:
        # Switched on after a pause, minutes before a slot: nobody chose that moment for it.
        new.update(status="held", warnings=[TOO_CLOSE])
    return new


def _change_pending(allowed: tuple, **changes) -> dict:
    state = load_state()
    if (state.get("pending") or {}).get("status") not in allowed:
        raise HTTPException(status_code=409, detail="Статус статьи уже изменился, обновите страницу")
    if update_pending(state, **changes) is None:
        raise HTTPException(status_code=409, detail="Статус статьи изменился в этот момент, попробуйте ещё раз")
    return _overview()


@admin_router.post("/skip")
async def skip_pending(user: AdminUser = Depends(require_admin)):
    """This week's article doesn't come out by itself. The draft stays."""
    return await asyncio.to_thread(_change_pending, ("scheduled", "held"), status="skipped")


@admin_router.post("/approve")
async def approve_pending(user: AdminUser = Depends(require_admin)):
    """Put a held or skipped draft (back) on schedule."""
    def approve():
        now = _utcnow()
        slot = _iso(next_slot(now, load_settings()))
        return _change_pending(("held", "skipped"), status="scheduled", slot=slot, publish_at=slot, warnings=[], seen=True)
    return await asyncio.to_thread(approve)


@admin_router.post("/rewrite")
async def rewrite_pending(user: AdminUser = Depends(require_admin)):
    """Another article, on another topic, for the same slot. The old draft stays a draft."""
    now = _utcnow()
    settings, state = await asyncio.to_thread(lambda: (load_settings(), load_state()))
    status = (state.get("pending") or {}).get("status")
    if not settings["enabled"]:
        raise HTTPException(status_code=409, detail="Автовыход выключен")
    if status in ("writing", "publishing"):
        raise HTTPException(status_code=409, detail="Статья сейчас пишется или выходит, подождите пару минут")
    slot = next_slot(now, settings)
    if slot - now < timedelta(minutes=15):
        raise HTTPException(status_code=409, detail="До выхода меньше 15 минут, новая статья не успеет")
    # Something on schedule is kept until the new one is ready; anything else is just history.
    keep = status in ("scheduled", "held", "skipped")
    task = asyncio.create_task(_write_draft(state, settings, slot, now, 1 if not keep else MAX_TRIES, replacing=keep))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "writing_started"}


class PushUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)       # before the length checks

    push_title: str = Field(min_length=3, max_length=60)
    push: str = Field(min_length=3, max_length=170)


@admin_router.put("/push")
async def set_push_text(update: PushUpdate, user: AdminUser = Depends(require_admin)):
    """The push goes to everyone and can't be taken back, so its text is editable too."""
    return await asyncio.to_thread(_change_pending, ("scheduled", "held", "skipped"),
                                   push_title=update.push_title, push=update.push)
