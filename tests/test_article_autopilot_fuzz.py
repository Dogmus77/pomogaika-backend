"""Random lives of the autopilot: restarts at any step, broken mail or model, an admin who
clicks at any moment. Whatever happens, the promises hold (see check())."""

import os
import random
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

import article_autopilot as ap
import content_routes as cr
from tests.test_article_autopilot import OWNER, SLOT, World, asyncio

WEEKS = 5
SEED = int(os.environ.get("FUZZ_SEED", 0))      # other lives: FUZZ_SEED=1000 pytest ...


class Crash(BaseException):
    """The process is killed here."""


class Life(World):
    def __init__(self, monkeypatch, seed):
        super().__init__(monkeypatch)
        self.rng, self.log, self.clock_push, self.approved, self.mail_at = random.Random(seed), [], [], set(), {}
        self.during_writing = lambda: setattr(self, "now", self.now + timedelta(minutes=self.rng.choice([1, 4, 12])))
        self.crashes = self.rng.choice([0, 0.01, 0.04])
        self.excused = []                  # times at which an admin or a pause explains a missing article
        self.reports, self.published = [], []
        for module, name in ((ap, "save_state"), (ap, "_set_published"), (ap, "_get_article")):
            monkeypatch.setattr(module, name, self.fragile(getattr(module, name)))
        for module, name in ((ap, "send_push_async"), (ap, "translate_article"), (cr, "write_article")):
            monkeypatch.setattr(module, name, self.fragile_async(getattr(module, name)))
        monkeypatch.setattr(ap.mailer, "send_text", self.mail)

        async def inline(fn, *a, **k):
            return fn(*a, **k)
        monkeypatch.setattr(asyncio, "to_thread", inline)      # threads would make this 20 times slower
        self.loop = asyncio.new_event_loop()
        monkeypatch.setattr(asyncio, "run", self.loop.run_until_complete)

    def maybe_crash(self):
        if self.rng.random() < self.crashes:
            self.log.append(f"{self.now:%d %H:%M} CRASH")
            raise Crash()

    def fragile(self, fn):
        def wrapped(*a, **k):
            self.maybe_crash()
            result = fn(*a, **k)
            if result is True:                     # _set_published
                self.published.append(self.now)
            self.maybe_crash()
            return result
        return wrapped

    def fragile_async(self, fn):
        async def wrapped(*a, **k):
            self.maybe_crash()
            if fn.__name__ == "push":
                self.clock_push.append((self.now, a[2]["article_id"]))
            result = await fn(*a, **k)
            self.maybe_crash()
            return result
        return wrapped

    def mail(self, to, subject, body, image=None):
        self.maybe_crash()
        if not self.mail_works:
            return False
        self.log.append(f"{self.now:%d %H:%M} mail: {subject}")
        for a in self.db.rows("articles"):
            if a["id"] in body and "Если ничего не делать" in body:
                self.mail_at.setdefault(a["id"], self.now)
        if any(x in subject for x in ("не выйдет", "не вышла", "ждёт вашего решения", "не написалась")):
            self.reports.append(self.now)
        self.maybe_crash()
        return True

    def admin(self):
        """One random click, as the card would allow it."""
        action = self.rng.choice(["skip", "approve", "rewrite", "time", "off_on", "edit", "hand", "delete", "mode", "unpublish"])
        p = ap._read(ap.STATE_KEY).get("pending") or {}
        rows = {a["id"]: a for a in self.db.rows("articles")}
        article = rows.get(p.get("article_id"))
        self.log.append(f"{self.now:%d %H:%M} admin {action} ({p.get('status')})")
        try:
            if action == "skip":
                self.call(ap.skip_pending)
            elif action == "approve":
                self.call(ap.approve_pending)
                self.approved.add(p["article_id"])
            elif action == "rewrite":
                self.rewrite()
            elif action == "time":
                self.on(now=self.now, weekday=self.rng.randint(1, 7), hour=self.rng.randint(8, 21))
            elif action == "off_on":
                self.call(ap.set_autopilot, ap.SettingsUpdate(enabled=False))
                pause = self.rng.choice([1, 30, 24 * 10])
                self.excused += [self.now + timedelta(hours=h) for h in range(0, pause, 24)]
                self.now += timedelta(hours=pause)
                self.on(now=self.now)
            elif action == "mode":
                self.on(now=self.now, mode=self.rng.choice(["review", "auto"]))
            elif action == "edit" and article:
                article["title"] += "!"
            elif action == "hand" and article:
                article["is_published"] = True
            elif action == "unpublish" and article:
                article["is_published"] = False
            elif action == "delete" and article:
                self.db.rows("articles").remove(article)
        except HTTPException:
            return
        except Crash:
            pass
        self.excused.append(self.now)
        if p.get("slot"):                  # a skipped or deleted article excuses its whole week
            self.excused.append(datetime.fromisoformat(p["slot"]))

    def live(self):
        self.now = SLOT - timedelta(days=self.rng.uniform(0, 7))
        mode = self.rng.choice(["review", "review", "auto"])
        while True:
            try:
                self.on(now=self.now, mode=mode)
                break
            except Crash:
                pass
        self.excused.append(self.now)
        clicks = self.rng.choice([0, 0.01, 0.04])
        start, end = self.now, self.now + timedelta(days=7 * WEEKS)
        while self.now < end:
            self.fail_writing = self.rng.random() < 0.15
            self.mail_works = self.rng.random() > 0.15
            before, did = len(self.clock_push), None
            settings, state = ap._read(ap.SETTINGS_KEY), ap._read(ap.STATE_KEY)
            try:
                did = asyncio.run(ap.tick(self.now))
                self.log.append(f"{self.now:%d %H:%M} {did}") if did not in ("waiting", "busy") else None
            except Crash:
                pass
            for at, article in self.clock_push[before:]:
                self.check_push(at, article, settings, state.get("pending") or {})
            if self.rng.random() < clicks:
                self.admin()
            if self.rng.random() > 0.004:
                step = timedelta(minutes=self.rng.choice([5, 5, 30, 60]))
                if did == "waiting":                    # nothing happens for hours: skip most of them
                    p = ap._read(ap.STATE_KEY).get("pending") or {}
                    ahead = [datetime.fromisoformat(p["publish_at"])] if p.get("status") == "scheduled" else []
                    slot = ap.upcoming_slot(self.now, ap.load_settings(), p)
                    ahead += [slot - lead for lead in ap.LEAD.values()] + [slot]
                    left = min([t - self.now for t in ahead if t > self.now], default=timedelta(0))
                    step = max(step, min(left - timedelta(minutes=30), timedelta(hours=8)))
                self.now += step
            else:                                                       # Render is down for hours
                self.now += timedelta(hours=self.rng.choice([6, 12, 30]))
                self.excused.append(self.now)
            if self.log and "CRASH" in self.log[-1]:
                self.now += timedelta(minutes=2)
        self.loop.close()
        return start, end

    # --- the promises ---

    def check_push(self, at, article, settings, pending):
        due = datetime.fromisoformat(pending["publish_at"])
        assert timedelta(0) <= at - due <= ap.MAX_DELAY, "a push at the wrong time"
        row = next((a for a in self.db.rows("articles") if a["id"] == article), None)
        assert row and row["is_published"], "a push about an article that isn't there"
        assert not pending.get("warnings"), "a push about an article with remarks"
        if settings["mode"] == "review":
            told = self.mail_at.get(article)
            assert article in self.approved or (told and due - told >= timedelta(hours=1)), "a push nobody was told about"


@pytest.mark.parametrize("block", range(4))
def test_random_lives(monkeypatch, block):
    pushes = 0
    for seed in range(block * 25 + SEED, block * 25 + SEED + 25):
        with monkeypatch.context() as m:
            life = Life(m, seed)
            try:
                start, end = life.live()
                ids = [a for _, a in life.clock_push]
                assert len(ids) == len(set(ids)), "the same article pushed twice"
                # no stretch longer than a week plus MIN_GAP without an article, a report or the admin's own doing
                marks = sorted(life.published + life.reports + life.excused + [start, end])
                gap = max(b - a for a, b in zip(marks, marks[1:]))
                assert gap <= timedelta(days=7) + ap.MIN_GAP, f"silence for {gap}"
                pushes += len(ids)
            except AssertionError as e:
                raise AssertionError(f"seed {seed}: {e}\n" + "\n".join(life.log[-40:])) from None
    assert pushes > 25                    # the simulation does get articles out
