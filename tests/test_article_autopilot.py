"""Weekly article: slots, drafting, review, publishing, at-most-once push. No network."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import article_autopilot as ap
import article_writer as aw
import content_routes as cr
import supabase_client
from auth import AdminUser
from tests.fake_supabase import FakeSupabase
from tests.prices_helpers import utc

OWNER = AdminUser("u1", "owner@example.com", "admin", "Owner")
# Thursday 24 Dec 2026, 15:00 Madrid (UTC+1)
SLOT = utc(2026, 12, 24, 14, 0)
DAY_BEFORE = SLOT - timedelta(hours=23)


class World:
    def __init__(self, monkeypatch):
        self.db, self.pushes, self.mails, self.written, self.translated = FakeSupabase(), [], [], [], []
        self.warnings, self.fail_writing, self.now, self.mail_works = [], False, None, True
        self.during_writing = self.during_translation = lambda: None
        self.lost = ()                     # languages whose translation fails while writing
        for m in (ap, cr, supabase_client):
            monkeypatch.setattr(m, "get_supabase", lambda: self.db)
        monkeypatch.setattr(ap, "_tick_lock", asyncio.Lock())
        monkeypatch.setattr(ap, "_utcnow", lambda: self.now)
        # DEFAULT NOW() follows the simulated time, or no draft would ever be younger than its slot
        monkeypatch.setattr(FakeSupabase, "clock", property(lambda db: (self.now or SLOT).isoformat(), lambda db, v: None), raising=False)

        async def write_article(day, history, topic_text=None):
            self.written.append((day, list(history)))
            self.during_writing()
            if self.fail_writing:
                raise RuntimeError("model down")
            n = len(self.written)
            draft = aw.Draft(title=f"Статья {n}", push_title=f"Пуш {n}", push="Текст пуша", body="**Тело**",
                             topic=f"topic{n}", warnings=list(self.warnings))
            row = self.db.table("articles").insert({
                "title": draft.title, "body": draft.body, "language": "ru", "image_url": f"https://photos/{n}.jpg",
                "translations": {l: {"title": l, "body": l} for l in ("en", "es", "uk", "be") if l not in self.lost}}).execute().data[0]
            return {"id": row["id"], "title": draft.title, "body": draft.body, "image_url": row["image_url"],
                    "language": "ru", "translations": row["translations"], "draft": draft}

        async def push(title, body, data=None, source_lang="ru"):
            self.pushes.append((title, body, data))
            return {"sent": 3, "failed": 0, "cleaned": 0}

        async def translate(title, body, lang):
            self.translated.append(title)
            self.during_translation()
            return {l: {"title": f"{l}:{title}", "body": body} for l in ("en", "es", "uk", "be")}

        monkeypatch.setattr(cr, "write_article", write_article)
        monkeypatch.setattr(ap, "send_push_async", push)
        monkeypatch.setattr(ap, "translate_article", translate)
        monkeypatch.setattr(ap.mailer, "send_text", self.send_mail)
        self.photos, self.photo_works = [], True
        monkeypatch.setattr(ap.mailer, "fetch_image", lambda url: (url.encode(), "jpeg") if self.photo_works else None)
        monkeypatch.setattr(ap.mailer, "configured", lambda: True)

    def send_mail(self, to, subject, body, image=None):
        if self.mail_works:
            self.mails.append((to, subject, body))
            self.photos.append(image)
        return self.mail_works

    def tick(self, now):
        """One check; mails about problems leave at the check after it."""
        self.now = now
        did = asyncio.run(ap.tick(now))
        for _ in range(3):
            state = ap._read(ap.STATE_KEY)
            if not (state.get("outbox") and self.mail_works):
                break
            assert asyncio.run(ap._mail(ap.load_settings(), *state["outbox"][0]))
            ap.save_state(state, outbox=state["outbox"][1:])
        return did

    def call(self, endpoint, *args, now=None):
        if now:
            self.now = now
        return asyncio.run(endpoint(*args, user=OWNER))

    def on(self, now=DAY_BEFORE, **kw):
        return self.call(ap.set_autopilot, ap.SettingsUpdate(enabled=True, **kw), now=now)

    def rewrite(self, now=None):
        self.now = now or self.now

        async def go():
            await ap.rewrite_pending(user=OWNER)
            await asyncio.gather(*ap._background)
        asyncio.run(go())

    @property
    def pending(self):
        return ap.load_state()["pending"]

    def article(self, i=0):
        return self.db.rows("articles")[i]


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


# --- slots ---

@pytest.mark.parametrize("now,expected", [
    (utc(2026, 12, 23, 12), SLOT), (SLOT - timedelta(seconds=1), SLOT), (SLOT, SLOT + timedelta(days=7)),
    (utc(2027, 3, 26, 12), utc(2027, 4, 1, 13)),      # summer time starts on 28 March: 15:00 stays 15:00
])
def test_next_slot(now, expected):
    assert ap.next_slot(now, ap.DEFAULTS) == expected


# --- the normal week ---

def test_off_by_default(w):
    assert w.tick(SLOT) == "off" and not w.db.writes()


def test_draft_a_day_before_then_published_with_one_push(w):
    w.on(now=DAY_BEFORE - timedelta(hours=5))
    assert w.tick(DAY_BEFORE - timedelta(hours=5)) == "waiting" and not w.written
    assert w.tick(DAY_BEFORE) == "scheduled"
    assert w.written == [(SLOT.date(), [])] and not w.article()["is_published"] and not w.pushes
    to, subject, body = w.mails[0]
    assert to == "owner@example.com" and subject == "Статья выйдет 24 декабря в 15:00: Статья 1"
    assert "/admin/#/articles/" + w.article()["id"] in body and "Пуш 1" in body and "**" not in body
    assert w.pending["seen"] is True

    assert w.tick(SLOT - timedelta(minutes=1)) == "waiting" and not w.pushes
    assert w.tick(SLOT + timedelta(minutes=3)) == "published"
    a = w.article()
    assert a["is_published"] and a["created_at"] == a["refreshed_at"] == (SLOT + timedelta(minutes=3)).isoformat()
    assert w.pushes == [("Пуш 1", "Текст пуша", {"type": "article", "article_id": a["id"]})]
    assert w.pending["push_result"] == {"sent": 3, "failed": 0} and not w.translated

    for h in (1, 24, 6 * 24 - 2):     # hours after the slot; the next draft is due at 6 days
        assert w.tick(SLOT + timedelta(hours=h)) == "waiting"
    assert len(w.pushes) == len(w.written) == 1
    assert w.tick(SLOT + timedelta(days=6, hours=1)) == "scheduled"
    assert w.written[1][1] == [{"topic": "topic1", "date": "2026-12-24"}]


def test_auto_mode_writes_two_hours_before_without_mail(w):
    w.on(mode="auto")
    assert w.tick(DAY_BEFORE) == "waiting"
    assert w.tick(SLOT - timedelta(minutes=110)) == "scheduled" and not w.mails
    assert w.tick(SLOT) == "published" and len(w.pushes) == 1


def test_no_push_when_switched_off(w):
    w.on(push=False); w.tick(DAY_BEFORE)
    assert "без пуша" in w.mails[0][2]
    assert w.tick(SLOT) == "published" and not w.pushes and w.article()["is_published"]


# --- the admin steps in ---

def test_edits_before_the_slot_are_published_and_retranslated(w):
    w.on(); w.tick(DAY_BEFORE)
    w.article()["title"] = "Поправленный заголовок"
    assert w.tick(SLOT) == "published"
    assert w.translated == ["Поправленный заголовок"]
    assert w.article()["translations"]["en"]["title"] == "en:Поправленный заголовок"


def test_missing_translation_is_filled_and_the_others_kept(w):
    w.on(); w.tick(DAY_BEFORE)
    del w.article()["translations"]["be"]
    w.tick(SLOT)
    assert set(w.article()["translations"]) == {"en", "es", "uk", "be"}


def test_skip_and_change_of_mind(w):
    w.on(); w.tick(DAY_BEFORE)
    assert w.call(ap.skip_pending)["pending"]["status"] == "skipped"
    assert w.tick(SLOT - timedelta(hours=1)) == "waiting"
    w.call(ap.approve_pending, now=SLOT - timedelta(hours=1))
    assert w.tick(SLOT) == "published" and len(w.pushes) == 1


def test_skipped_week_is_followed_by_a_new_article(w):
    w.on(); w.tick(DAY_BEFORE); w.call(ap.skip_pending)
    w.tick(SLOT + timedelta(minutes=5))
    assert not w.article()["is_published"] and not w.pushes
    assert w.tick(SLOT + timedelta(days=6, hours=2)) == "scheduled" and len(w.written) == 2


def test_published_by_hand_is_not_pushed(w):
    w.on(); w.tick(DAY_BEFORE)
    w.article()["is_published"] = True
    assert w.tick(SLOT) == "published_by_hand" and not w.pushes and w.pending["status"] == "published"


def test_deleted_draft(w):
    w.on(); w.tick(DAY_BEFORE)
    w.db.rows("articles").clear()
    assert w.tick(SLOT) == "gone" and not w.pushes


def test_rewrite_replaces_the_article_for_the_slot(w):
    w.on(); w.tick(DAY_BEFORE)
    w.rewrite()
    assert w.pending["title"] == "Статья 2" and w.pending["status"] == "scheduled"
    w.tick(SLOT)
    assert [a["is_published"] for a in w.db.rows("articles")] == [False, True] and len(w.pushes) == 1


def test_failed_rewrite_keeps_the_old_article_on_schedule(w):
    w.on(); w.tick(DAY_BEFORE)
    w.fail_writing = True
    w.rewrite()
    assert w.pending["title"] == "Статья 1" and w.pending["rewrite_failed"]
    assert w.tick(DAY_BEFORE + timedelta(minutes=5)) == "waiting"
    assert w.mails[-1][1] == "Другая статья не написалась" and "выйдет 24 декабря в 15:00" in w.mails[-1][2]
    assert w.tick(SLOT) == "published"


def test_new_time_moves_the_waiting_draft(w):
    w.on(); w.tick(DAY_BEFORE)
    w.on(weekday=5, hour=12)
    assert w.tick(SLOT) == "waiting"
    assert w.tick(utc(2026, 12, 25, 11, 0)) == "published" and len(w.written) == 1


def test_switching_back_on_does_not_publish_at_once(w):
    w.on(); w.tick(DAY_BEFORE)
    w.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
    assert w.tick(SLOT + timedelta(minutes=1)) == "off"
    w.on(now=SLOT + timedelta(hours=1))
    assert w.tick(SLOT + timedelta(hours=1)) == "waiting" and not w.pushes


def test_too_late_for_a_check_means_next_week(w):
    w.on(now=SLOT - timedelta(hours=2))
    assert w.tick(SLOT - timedelta(hours=2)) == "failed" and not w.written
    assert "не успели" in w.mails[0][2]
    assert w.tick(SLOT - timedelta(hours=1)) == "waiting" and len(w.mails) == 1      # said once
    assert w.tick(SLOT + timedelta(days=6, hours=1)) == "scheduled"


# --- things go wrong ---

@pytest.mark.parametrize("mode", ["review", "auto"])
def test_article_with_warnings_waits_for_approval(w, mode):
    w.warnings = ["заголовок длиннее 60 символов"]
    w.on(mode=mode)
    assert w.tick(SLOT - timedelta(minutes=100) if mode == "auto" else DAY_BEFORE) == "held"
    assert "НЕ выйдет" in w.mails[0][2] and "длиннее 60" in w.mails[0][2]
    assert w.tick(SLOT - timedelta(minutes=30)) == "held"
    w.call(ap.approve_pending, now=SLOT - timedelta(minutes=30))
    assert w.tick(SLOT) == "published"


def test_writing_is_retried_three_times_then_reported(w):
    w.fail_writing = True
    w.on()
    assert w.tick(DAY_BEFORE) == "retry"
    assert w.tick(DAY_BEFORE + timedelta(minutes=5)) == "busy"
    assert w.tick(DAY_BEFORE + timedelta(minutes=25)) == "retry"
    assert w.tick(DAY_BEFORE + timedelta(minutes=50)) == "failed"
    assert w.tick(DAY_BEFORE + timedelta(minutes=80)) == "waiting" and len(w.written) == 3      # for next week
    assert len(w.mails) == 1 and "не выйдет" in w.mails[0][1]
    w.fail_writing = False
    assert w.tick(DAY_BEFORE + timedelta(days=7)) == "scheduled"      # next week is a fresh start


def test_short_downtime_publishes_late_long_one_does_not(w):
    w.on(); w.tick(DAY_BEFORE)
    assert w.tick(SLOT + timedelta(hours=5)) == "missed" and not w.pushes and not w.article()["is_published"]
    assert "не вышла" in w.mails[-1][1]


def test_crash_after_publishing_still_pushes_once(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="publishing", started_at=SLOT.isoformat())
    w.article().update(is_published=True, created_at=(SLOT + timedelta(minutes=1)).isoformat())
    assert w.tick(SLOT + timedelta(minutes=5)) == "busy"
    assert w.tick(SLOT + timedelta(minutes=35)) == "published" and len(w.pushes) == 1


def test_crash_while_pushing_never_pushes_again(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="publishing", started_at=SLOT.isoformat(), push_started=True)
    w.article().update(is_published=True, created_at=SLOT.isoformat())
    assert w.tick(SLOT + timedelta(minutes=35)) == "published" and not w.pushes


def test_push_cut_off_by_a_restart_is_shown_not_repeated(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="published", started_at=SLOT.isoformat(), push_started=True)
    assert w.tick(SLOT + timedelta(minutes=40)) == "push_lost" and "перезапустился" in w.pending["push_result"]["error"]
    assert w.tick(SLOT + timedelta(minutes=45)) == "waiting" and not w.pushes


def test_push_failure_is_recorded_not_repeated(w, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("fcm down")
    w.on(); w.tick(DAY_BEFORE)
    monkeypatch.setattr(ap, "send_push_async", boom)
    assert w.tick(SLOT) == "published" and w.article()["is_published"]
    assert w.pending["push_result"] == {"error": "fcm down"}


def test_two_processes_publish_and_push_once(w):
    """Render runs the old and the new process side by side during a deploy."""
    w.on(); w.tick(DAY_BEFORE)
    settings, a, b = ap.load_settings(), ap.load_state(), ap.load_state()

    async def both():
        return await asyncio.gather(ap._publish(a, settings, SLOT), ap._publish(b, settings, SLOT))
    w.now = SLOT
    assert sorted(asyncio.run(both())) == ["busy", "published"] and len(w.pushes) == 1


# --- found in review ---

def test_publishing_that_keeps_failing_ends_and_the_next_week_goes_on(w):
    w.on(); w.tick(DAY_BEFORE)
    w.db.fail_on("articles", "update", times=99)
    for m in (0, 35, 70):
        with pytest.raises(Exception):
            w.tick(SLOT + timedelta(minutes=m))
    w.db._failures.clear()
    assert w.tick(SLOT + timedelta(hours=9)) == "missed" and not w.pushes and not w.article()["is_published"]
    assert "не вышла" in w.mails[-1][1]
    assert w.tick(SLOT + timedelta(days=6, hours=1)) == "scheduled"


def test_stuck_publishing_is_not_revived_by_switching_back_on(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="publishing", started_at=SLOT.isoformat())
    w.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
    late = SLOT + timedelta(days=20, hours=12)
    w.on(now=late)
    assert w.tick(late) == "missed" and not w.pushes


def test_article_out_but_push_too_late_is_not_pushed_at_night(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="publishing", started_at=SLOT.isoformat())
    w.article().update(is_published=True, created_at=SLOT.isoformat())
    assert w.tick(SLOT + timedelta(hours=10)) == "published" and not w.pushes


def test_manual_generation_does_not_disturb_the_draft_being_written(w):
    w.on()
    w.during_writing = lambda: ap.remember_topic("manual", SLOT.date())
    assert w.tick(DAY_BEFORE) == "scheduled" and len(w.db.rows("articles")) == 1
    assert [h["topic"] for h in ap.topic_history()] == ["manual", "topic1"]


def test_rewrite_cut_off_by_a_restart_brings_the_old_article_back(w):
    w.on(); w.tick(DAY_BEFORE)
    w.during_writing = lambda: (_ for _ in ()).throw(KeyboardInterrupt())      # the process dies
    with pytest.raises(KeyboardInterrupt):
        w.rewrite()
    w.during_writing = lambda: None
    assert w.pending["status"] == "writing" and "previous" not in w.call(ap.get_autopilot)["pending"]
    assert w.tick(DAY_BEFORE + timedelta(minutes=10)) == "busy"
    assert w.tick(DAY_BEFORE + timedelta(minutes=31)) == "rewrite_failed"
    assert w.pending["title"] == "Статья 1" and w.pending["status"] == "scheduled"
    assert w.tick(SLOT) == "published"


def test_last_minute_rewrite_waits_for_a_look(w):
    w.on(); w.tick(DAY_BEFORE)
    w.rewrite(now=SLOT - timedelta(minutes=16))
    assert w.pending["status"] == "held" and "меньше трёх часов" in w.pending["warnings"][0]
    assert w.tick(SLOT + timedelta(minutes=1)) != "published" and not w.pushes


def test_last_minute_rewrite_in_auto_mode_comes_out(w):
    w.on(mode="auto"); w.tick(SLOT - timedelta(minutes=100))
    w.rewrite(now=SLOT - timedelta(minutes=16))
    assert w.tick(SLOT) == "published" and w.pushes[0][0] == "Пуш 2"


def test_review_without_a_delivered_mail_is_not_consent(w, monkeypatch):
    w.on(); w.mail_works = False
    ticks = [w.tick(DAY_BEFORE + timedelta(minutes=5 * i)) for i in range(4)]
    assert ticks == ["mail_retry", "mail_retry", "held", "held"] and w.pending["warnings"] == [ap.NO_MAIL]
    assert w.tick(SLOT + timedelta(minutes=1)) != "published" and not w.pushes


@pytest.mark.parametrize("warnings", [[], ["замечание"]])
def test_the_photo_comes_with_the_mail(w, warnings):
    w.warnings = warnings
    w.on(); w.tick(DAY_BEFORE)
    assert w.photos == [(b"https://photos/1.jpg", "jpeg")] and "Фото приложить" not in w.mails[0][2]


def test_photo_that_does_not_load_does_not_stop_the_mail(w):
    w.photo_works = False
    w.on()
    assert w.tick(DAY_BEFORE) == "scheduled" and w.photos == [None]
    assert w.mails[0][2].endswith("Фото приложить не удалось, вот ссылка: https://photos/1.jpg")
    assert w.tick(SLOT) == "published"


def test_outbox_written_before_photos_still_goes_out(w):
    w.on(); state = ap.load_state()
    ap.save_state(state, outbox=[["Тема", "Текст"]])
    asyncio.run(ap.tick(DAY_BEFORE - timedelta(hours=5)))
    assert w.mails == [("owner@example.com", "Тема", "Текст")] and w.photos == [None]


def test_problem_mail_waits_for_the_mail_server(w):
    w.fail_writing, w.mail_works = True, False
    w.on(mode="auto")
    w.tick(SLOT - timedelta(minutes=10)); w.tick(SLOT + timedelta(minutes=5))
    assert w.pending["status"] == "failed" and not w.mails and len(ap.load_state()["outbox"]) == 1
    w.mail_works = True
    asyncio.run(ap.tick(SLOT + timedelta(minutes=10)))
    assert len(w.mails) == 1 and not ap.load_state()["outbox"]
    asyncio.run(ap.tick(SLOT + timedelta(minutes=15)))
    assert len(w.mails) == 1


def test_mail_that_goes_out_at_the_second_try_counts(w):
    w.on(); w.mail_works = False
    assert w.tick(DAY_BEFORE) == "mail_retry"
    w.mail_works = True
    assert w.tick(DAY_BEFORE + timedelta(minutes=5)) == "scheduled" and w.pending["seen"]
    assert w.tick(SLOT) == "published"


def test_deleted_while_translating_is_not_pushed(w):
    w.on(); w.tick(DAY_BEFORE)
    w.article()["title"] = "Правка"
    w.during_translation = lambda: w.db.rows("articles").clear()
    assert w.tick(SLOT) == "gone" and not w.pushes


def test_deleted_right_before_the_update_is_not_pushed(w):
    w.on(); w.tick(DAY_BEFORE)
    w.db.hooks[("articles", "update")] = lambda db: db.rows("articles").clear()
    assert w.tick(SLOT) == "gone" and not w.pushes


def test_published_by_hand_while_translating_is_not_pushed(w):
    w.on(); w.tick(DAY_BEFORE)
    w.article()["title"] = "Правка"
    w.during_translation = lambda: w.article().update(is_published=True)
    assert w.tick(SLOT) == "published_by_hand" and not w.pushes


def test_edit_saved_while_translating_is_translated_too(w):
    w.on(); w.tick(DAY_BEFORE)
    w.article()["title"] = "Правка 1"
    w.during_translation = lambda: w.article().update(title="Правка 2")
    assert w.tick(SLOT) == "published" and w.translated == ["Правка 1", "Правка 2"]
    assert w.article()["translations"]["es"]["title"] == "es:Правка 2"


@pytest.mark.parametrize("over", ["skipped", "published"])
def test_new_weekday_does_not_bring_a_second_article_the_same_week(w, over):
    w.on(mode="auto"); w.tick(SLOT - timedelta(minutes=100))
    if over == "skipped":
        w.call(ap.skip_pending)
    else:
        w.tick(SLOT)
    o = w.on(now=SLOT + timedelta(minutes=5), weekday=5)          # Friday, tomorrow
    assert o["next_slot"] == (SLOT + timedelta(days=8)).isoformat()
    assert w.tick(SLOT + timedelta(hours=23)) == "waiting" and len(w.written) == 1
    assert w.tick(SLOT + timedelta(days=7, hours=22, minutes=30)) == "scheduled"


def pause(w, until):
    w.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
    return w.on(now=until)


@pytest.mark.parametrize("held", [False, True])
def test_after_a_long_pause_the_old_draft_stays_a_draft_and_the_week_gets_a_new_one(w, held):
    w.warnings = ["замечание"] if held else []
    w.on(); w.tick(DAY_BEFORE)
    w.warnings = []
    back = SLOT + timedelta(days=20)                               # Wednesday, a day before a slot
    pause(w, back)
    assert w.tick(back + timedelta(minutes=1)) == "scheduled" and w.pending["title"] == "Статья 2"
    assert w.tick(SLOT + timedelta(days=21)) == "published"
    assert [a["is_published"] for a in w.db.rows("articles")] == [False, True] and len(w.pushes) == 1


def test_short_pause_right_before_the_slot_asks_first(w):
    w.on(now=DAY_BEFORE); w.tick(DAY_BEFORE)
    w.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
    w.tick(SLOT + timedelta(hours=1))
    # the slot passed while it was off; the new time is minutes away
    ap.update_pending(ap.load_state(), publish_at=(SLOT - timedelta(days=7)).isoformat())
    o = w.on(now=SLOT - timedelta(minutes=5))
    assert o["pending"]["status"] == "held" and w.tick(SLOT) != "published" and not w.pushes
    assert w.mails[-1][1].startswith("Статья ждёт вашего решения")
    w.call(ap.approve_pending, now=SLOT - timedelta(minutes=1))
    assert w.tick(SLOT) == "published"


def test_small_move_on_the_day_keeps_the_day(w):
    w.on(); w.tick(DAY_BEFORE)
    w.on(now=SLOT - timedelta(hours=2), minute=30)
    assert w.pending["status"] == "scheduled"
    assert w.tick(SLOT) == "waiting"
    assert w.tick(SLOT + timedelta(minutes=30)) == "published" and len(w.pushes) == 1


def test_mail_lost_in_a_restart_is_sent_again_before_anything_comes_out(w):
    w.on(); w.tick(DAY_BEFORE)
    p = {k: v for k, v in w.pending.items() if k != "seen"}          # died between save and mail
    ap.save_state(ap.load_state(), pending=p); w.mails.clear()
    assert w.tick(DAY_BEFORE + timedelta(minutes=5)) == "scheduled" and len(w.mails) == 1
    assert w.tick(SLOT) == "published"


def test_lost_mail_noticed_only_at_the_slot_means_no_push(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.save_state(ap.load_state(), pending={k: v for k, v in w.pending.items() if k != "seen"})
    assert w.tick(SLOT + timedelta(minutes=1)) == "held" and not w.pushes
    assert "НЕ выйдет" in w.mails[-1][2]


def test_switching_from_auto_to_review_asks_for_a_look(w):
    w.on(mode="auto"); w.tick(SLOT - timedelta(minutes=110))
    w.on(now=SLOT - timedelta(minutes=60), mode="review")
    assert w.tick(SLOT - timedelta(minutes=55)) == "held" and len(w.mails) == 1
    assert w.tick(SLOT) == "waiting" or not w.pushes


def test_slot_lost_to_failed_writing_is_reported(w):
    w.on(mode="auto"); w.fail_writing = True
    assert w.tick(SLOT - timedelta(minutes=10)) == "retry"
    assert w.tick(SLOT + timedelta(minutes=5)) == "failed" and len(w.mails) == 1
    assert w.tick(SLOT + timedelta(minutes=10)) == "waiting" and len(w.mails) == 1
    w.fail_writing = False
    assert w.tick(SLOT + timedelta(days=7, minutes=-100)) == "scheduled"


@pytest.mark.parametrize("by_hand", [False, True])
def test_draft_finished_after_its_slot_still_comes_out(w, by_hand):
    w.on(mode="auto")
    w.during_writing = lambda: setattr(w, "now", SLOT + timedelta(minutes=2))      # wrote for 5 minutes
    assert w.tick(SLOT - timedelta(minutes=3)) == "scheduled"
    assert w.article()["created_at"] > SLOT.isoformat()
    w.article()["is_published"] = by_hand
    assert w.tick(SLOT + timedelta(minutes=5)) == ("published_by_hand" if by_hand else "published")
    assert len(w.pushes) == (0 if by_hand else 1)


def test_pulled_after_a_crash_is_not_published_again(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="publishing", started_at=SLOT.isoformat())
    w.article().update(is_published=False, created_at=(SLOT + timedelta(minutes=1)).isoformat())
    assert w.tick(SLOT + timedelta(minutes=35)) == "skipped" and not w.pushes and not w.article()["is_published"]


def test_dead_writing_does_not_block_settings_while_off(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="writing", started_at=DAY_BEFORE.isoformat())
    w.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
    assert w.on(now=DAY_BEFORE + timedelta(hours=2), hour=12)["settings"]["hour"] == 12


def test_saving_other_settings_does_not_move_a_due_article(w):
    w.on(); w.tick(DAY_BEFORE)
    w.on(now=SLOT + timedelta(minutes=2), notify_email="new@example.com")
    assert w.tick(SLOT + timedelta(minutes=3)) == "published"


def test_time_cannot_be_changed_while_writing(w):
    w.on(); w.tick(DAY_BEFORE)
    ap.update_pending(ap.load_state(), status="writing", started_at=DAY_BEFORE.isoformat())
    with pytest.raises(HTTPException) as e:
        w.on(hour=12)
    assert e.value.status_code == 409 and ap.load_settings()["hour"] == 15


def test_mail_names_the_missing_translation(w):
    w.on(); w.tick(DAY_BEFORE)
    assert "перевода" not in w.mails[0][2]
    w.lost = ("be", "en")
    w.rewrite()
    assert "Не хватает перевода: английский, белорусский." in w.mails[-1][2]
    assert w.pending["status"] == "scheduled"
    assert w.tick(SLOT) == "published" and set(w.article(1)["translations"]) == {"en", "es", "uk", "be"}


def test_mail_about_a_held_draft_names_the_missing_translation(w):
    w.warnings, w.lost = ["Слишком короткая"], ("uk",)
    w.on()
    assert w.tick(DAY_BEFORE) == "held"
    assert "НЕ выйдет" in w.mails[0][2] and "Не хватает перевода: украинский." in w.mails[0][2]


def test_failed_translation_keeps_the_previous_one(w, monkeypatch):
    async def nothing(title, body, lang):
        return {}
    w.on(); w.tick(DAY_BEFORE)
    w.article()["title"] = "Правка"
    monkeypatch.setattr(ap, "translate_article", nothing)
    assert w.tick(SLOT) == "published" and set(w.article()["translations"]) == {"en", "es", "uk", "be"}


def test_push_text_can_be_edited(w):
    w.on(); w.tick(DAY_BEFORE)
    w.call(ap.set_push_text, ap.PushUpdate(push_title=" Новый пуш ", push="Другой текст"))
    w.tick(SLOT)
    assert w.pushes[0][:2] == ("Новый пуш", "Другой текст")
    with pytest.raises(HTTPException):
        w.call(ap.set_push_text, ap.PushUpdate(push_title="Поздно", push="уже ушёл"))
    with pytest.raises(ValueError):
        ap.PushUpdate(push_title="    ", push="текст")


def test_manual_generation_works_without_the_history(monkeypatch):
    db, wrote = FakeSupabase(), []
    for m in (ap, cr):
        monkeypatch.setattr(m, "get_supabase", lambda: db)
    db.fail_on("app_state", "select", times=5)

    async def write_article(day, history, topic_text=None):
        wrote.append(history)
        return {"draft": aw.Draft(topic="pizza_series")}
    monkeypatch.setattr(cr, "write_article", write_article)
    asyncio.run(cr._generate_article_task())
    assert wrote == [[]]


# --- admin endpoints ---

def test_overview_and_validation(w):
    o = w.call(ap.get_autopilot, now=DAY_BEFORE)
    assert o["settings"]["enabled"] is False and o["pending"] is None and o["next_slot"] == SLOT.isoformat()
    assert "виноградин" in o["occasion"]
    o = w.on(notify_email=" me@example.com ")
    assert o["settings"]["notify_email"] == "me@example.com"
    with pytest.raises(HTTPException) as e:
        w.on(notify_email="nonsense")
    assert e.value.status_code == 422
    with pytest.raises(ValueError):
        ap.SettingsUpdate(hour=3)
    for endpoint in (ap.skip_pending, ap.approve_pending):
        with pytest.raises(HTTPException) as e:
            w.call(endpoint)
        assert e.value.status_code == 409
    w.tick(DAY_BEFORE)
    assert "text_hash" not in w.call(ap.get_autopilot)["pending"]


def test_routes_are_admin_only():
    from fastapi.testclient import TestClient
    import main
    client = TestClient(main.app)          # no `with`: startup jobs must not run
    for method, path in (("get", ""), ("put", ""), ("post", "/skip"), ("post", "/approve"), ("post", "/rewrite"), ("put", "/push")):
        r = getattr(client, method)(f"/admin/autopilot{path}", headers={"Authorization": "nope"})
        assert r.status_code == 401, path


# --- write_article: the glue in content_routes ---

def test_write_article_saves_a_translated_draft(monkeypatch):
    db = FakeSupabase()
    db.table("experts").insert({"id": "e1", "name": "Николай"}).execute()
    db.table("articles").insert({"id": "old", "title": "Старая", "image_url": "used.jpg", "is_published": True}).execute()
    monkeypatch.setattr(cr, "get_supabase", lambda: db)
    seen = {}

    async def shortlist(topic):
        return {}

    async def ask(prompt):
        seen["prompt"] = prompt
        return "TITLE: Гости через час\nPUSH_TITLE: Гости\nPUSH: Что взять к браваc\nIMAGE: friends wine\nBODY:\n" + "слово " * 400

    async def translate(title, body, lang):
        return {"en": {"title": "Guests", "body": body}}

    def photo(query, used):
        seen["photo"] = (query, used)
        return {"url": "new.jpg", "photographer_name": "P", "photographer_url": "u", "source_name": "Pexels", "source_url": "s"}
    monkeypatch.setattr(aw, "catalogue_shortlist", shortlist)
    monkeypatch.setattr(cr, "_ask_article_model", ask)
    monkeypatch.setattr(cr, "translate_article", translate)
    monkeypatch.setattr(cr, "_fetch_stock_image", photo)
    got = asyncio.run(cr.write_article(SLOT.date(), [], "Соседка зовёт на чай"))
    row = db.rows("articles")[1]
    assert got["image_url"] == "new.jpg" and got["id"] == row["id"] and row["is_published"] is False and row["image_url"] == "new.jpg"
    assert row["body"].endswith("*Фото: [P](u) / [Pexels](s)*") and row["translations"]["en"]["title"] == "Guests"
    assert got["draft"].push == "Что взять к бравас"        # the last letter was Latin
    assert got["language"] == "ru" and got["translations"] == row["translations"]
    assert "Соседка зовёт на чай" in seen["prompt"] and "- Старая" in seen["prompt"]
    assert seen["photo"] == ("friends wine", frozenset({"used.jpg"}))


def test_manual_generation_remembers_the_topic(monkeypatch):
    db = FakeSupabase()
    for m in (ap, cr):
        monkeypatch.setattr(m, "get_supabase", lambda: db)

    async def write_article(day, history, topic_text=None):
        return {"draft": aw.Draft(topic="custom" if topic_text else "pizza_series")}
    monkeypatch.setattr(cr, "write_article", write_article)
    asyncio.run(cr._generate_article_task())
    asyncio.run(cr._generate_article_task("своя тема"))
    assert [h["topic"] for h in ap.topic_history()] == ["pizza_series"]
