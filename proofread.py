"""
Words spelled with letters of the wrong alphabet, found and corrected in generated texts.

Haiku now and then slips Latin letters into a Cyrillic word ("patrebны", "танiны"), leaves
a word in Latin transcription ("talerka"), a Russian spelling in Belarusian ("вазьмите") or
a Russian word in English. On 2026-12-24 a quarter of the uk and be articles had some.

- fix_texts(): every new translation and every generated article goes through it.
- check_all(): hourly; articles, events and expert bios whose text changed since the last
  check, whatever changed it. Each version of a text is checked once.

Finding the words is plain code and costs nothing. Lookalike letters are swapped in code
too; for the rest a model gives the right word, and code checks it before putting it in.
Corrections are logged and kept in app_state ("proofread"), old word and new.
TEXT_CHECK=off disables the hourly check (local runs).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from claude_client import HAIKU, structured_json
from supabase_client import get_supabase

logger = logging.getLogger(__name__)

# Haiku made the mistakes, so a stronger model corrects them; Haiku only stands in for it.
# Sonnet slips too ("цэн내кі", "відамі" for "вінамі"), so it's asked three times and the
# most frequent answer is taken.
MODELS = (("claude-sonnet-5-5", 3), (HAIKU, 1))

LANG_NAMES = {"en": "English", "es": "Spanish as spoken in Spain", "ru": "Russian",
              "uk": "Ukrainian", "be": "Belarusian (official orthography)"}
CYRILLIC_LANGS = ("ru", "uk", "be")

CYR, LAT = "\u0400-\u04ff", "A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f"
WORD = re.compile(r"[^\W\d_]+(?:['’ʼ][^\W\d_]+)*")
OTHER = re.compile(f"(?![{CYR}{LAT}ªºʼ])[^\\W\\d_]")          # any third alphabet (ʼ is an apostrophe)
MIXED = re.compile(f"[{CYR}][{LAT}]|[{LAT}][{CYR}]")
HAS_CYR = re.compile(f"[{CYR}]")
LATIN_LOWER = re.compile("[a-z\u00df-\u00f6\u00f8-\u00ff]{3,}")
# Letters the language doesn't have: the word is Russian, or spelled the Russian way.
ALIEN = {"be": re.compile("[ищъ]", re.I), "uk": re.compile("[ыэёъ]", re.I)}
LINK = re.compile(r"\]\([^)]*\)|https?://\S+")          # addresses are not words

_TWINS = dict(zip("aceopxyABCEHKMOPTX", "асеорхуАВСЕНКМОРТХ"))
_TWINS_UK_BE = {**_TWINS, "i": "і", "I": "І", "í": "і", "ï": "ї"}


def _plain(word: str) -> str:
    """'Rías' and 'rias' are the same word when looking it up in the original."""
    return "".join(c for c in unicodedata.normalize("NFD", word.lower()) if not unicodedata.combining(c))


# --- finding ----------------------------------------------------------------------------------

class Fragment(NamedTuple):
    start: int
    end: int
    text: str
    certain: bool          # surely wrong; otherwise it may be a name or a term and stay


def _is_wrong(word: str, lang: str, known: Optional[set]) -> Optional[bool]:
    """True = surely wrong, False = suspicious, None = fine."""
    if MIXED.search(word) or OTHER.search(word):
        return True
    if lang not in CYRILLIC_LANGS:
        return True if HAS_CYR.search(word) else None
    if lang in ALIEN and ALIEN[lang].search(word):
        return True
    # Latin words are normal here (wines, grapes), unless the original doesn't have them.
    if known is not None and LATIN_LOWER.fullmatch(word) and _plain(word) not in known:
        return False
    return None


def find_wrong(text: str, lang: str, source: Optional[str] = None) -> list[Fragment]:
    """Fragments of `text` in letters of the wrong alphabet; neighbouring words are one fragment."""
    known = {_plain(w) for w in WORD.findall(source)} if source is not None else None
    links = [m.span() for m in LINK.finditer(text)]
    found: list[Fragment] = []
    for m in WORD.finditer(text):
        wrong = _is_wrong(m.group(), lang, known)
        if wrong is None or any(a <= m.start() < b for a, b in links):
            continue
        last = found[-1] if found else None
        if last and re.fullmatch(" +", text[last.end:m.start()]):
            found[-1] = Fragment(last.start, m.end(), text[last.start:m.end()], last.certain or wrong)
        else:
            found.append(Fragment(m.start(), m.end(), m.group(), wrong))
    return found


def _swap_twins(word: str, lang: str) -> str:
    """'танiны' with a Latin i, 'Тempranillo' with a Cyrillic Т: single letters that look the
    same in both alphabets. Longer runs ('возьмicie') may be misspelled, those go to the model."""
    if not MIXED.search(word) or OTHER.search(word):
        return word
    twins = _TWINS_UK_BE if lang in ("uk", "be") else _TWINS
    latin, cyrillic = re.findall(f"[{LAT}]+", word), re.findall(f"[{CYR}]+", word)
    if lang in CYRILLIC_LANGS and all(run in twins for run in latin):
        return "".join(twins.get(c, c) for c in word)
    back = {v: k for k, v in _TWINS.items()}
    glued = word[0].islower() and word[1].isupper()      # "аCondis" is "а Condis"
    if not glued and len("".join(latin)) > 2 and all(run in back for run in cyrillic):
        return "".join(back.get(c, c) for c in word)
    return word


# --- correcting -------------------------------------------------------------------------------

SYSTEM_PROMPT = """You proofread texts of Pomogaika, an app that helps people choose wine in Spanish supermarkets.

A program found fragments that may contain letters of the wrong alphabet or a word left in another language. For every item return the replacement that goes exactly in the place of the fragment; "context" is the text around it.

- Write the word as it is correctly spelled in the language of the text, in the grammatical form the sentence needs. Keep the capitalization.
- Never mix Latin and Cyrillic letters in one word.
- An item with "surely_wrong": true must change. In an English or Spanish text nothing stays in Cyrillic: translate the fragment.
- The words around the fragment stay, so don't repeat them in the replacement.
- The name of a wine, grape, region, store, dish or brand may be in Latin letters if that is how it is normally written.
- Words that ran together get a space between them.
- If the fragment is right as it is, return it unchanged.
- Return only the replacement: no quotes, Markdown or comments. Don't change anything else in the sentence."""

AROUND = 200          # characters of context on each side

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "replacement": {"type": "string"}},
        "required": ["id", "replacement"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}


DOUBLED = re.compile(r"\b(\w+) \1\b", re.I)


def _acceptable(old: Fragment, context: str, new: str, lang: str) -> bool:
    if new == old.text:
        return not old.certain
    return (bool(new.strip()) and len(new) <= 3 * len(old.text) + 20
            and not re.search(r"[\n*_#<>\[\]()\ufffd]", new) and not find_wrong(new, lang)
            and len(DOUBLED.findall(context.replace(old.text, new))) <= len(DOUBLED.findall(context)))


class Fixed(NamedTuple):
    fields: dict[str, str]
    changes: list[tuple[str, str]]
    complete: bool         # False: the model couldn't be asked, worth trying again later


async def _fix(fields: dict[str, str], lang: str, source: Optional[dict[str, str]] = None) -> Fixed:
    changes: list[tuple[str, str]] = []

    def swap(m: re.Match) -> str:
        new = _swap_twins(m.group(), lang)
        if new != m.group():
            changes.append((m.group(), new))
        return new

    def outside_links(text: str, change) -> str:
        parts, at = [], 0
        for link in LINK.finditer(text):
            parts += [change(text[at:link.start()]), link.group()]
            at = link.end()
        return "".join(parts) + change(text[at:])

    fields = {k: outside_links(v, lambda t: WORD.sub(swap, t)) if v else v for k, v in fields.items()}
    original = "\n\n".join(v for v in source.values() if v) if source else None

    asked: dict[str, tuple[Fragment, str]] = {}          # each fragment once, with the text around it
    for text in fields.values():
        for f in find_wrong(text or "", lang, original):
            asked.setdefault(f.text, (f, text[max(0, f.start - AROUND):f.end + AROUND]))
    if not asked:
        return Fixed(fields, changes, True)

    fixes: dict[str, str] = {}
    answered = False
    for model, times in MODELS:
        left = [(f, context) for text, (f, context) in asked.items() if text not in fixes]
        if not left:
            break
        request = {"language": LANG_NAMES.get(lang, lang), **({"original": original} if original else {}),
                   "items": [{"id": i, "fragment": f.text, "surely_wrong": f.certain, "context": context}
                             for i, (f, context) in enumerate(left)]}
        replies = await asyncio.gather(*(structured_json(
            system=SYSTEM_PROMPT, user=json.dumps(request, ensure_ascii=False), schema=SCHEMA,
            label=f"Proofread {lang}", model=model, effort="low", max_tokens=8000, timeout=90, max_retries=1)
            for _ in range(times)))
        votes: dict[str, Counter] = {}
        for data in replies:
            answered = answered or data is not None
            for item in (data or {}).get("items") or []:
                i, new = item.get("id"), (item.get("replacement") or "").strip()
                if isinstance(i, int) and 0 <= i < len(left) and _acceptable(*left[i], new, lang):
                    votes.setdefault(left[i][0].text, Counter())[new] += 1
                else:
                    logger.warning(f"Proofread {lang}: reply not used: {item}")
        for old, answers in votes.items():
            if len(answers) > 1:
                logger.info(f"Proofread {lang}: {old}: {dict(answers)}")
            fixes[old] = answers.most_common(1)[0][0]

    for name, text in fields.items():
        for f in reversed(find_wrong(text or "", lang, original)):
            new = fixes.get(f.text, f.text)
            if new != f.text:
                text = text[:f.start] + new + text[f.end:]
        fields[name] = text
    changes += [(old, new) for old, new in fixes.items() if old != new]
    if missed := [t for t, (f, _) in asked.items() if f.certain and t not in fixes]:
        logger.warning(f"Proofread {lang}: left as they are: {missed}")
    return Fixed(fields, changes, answered)


async def fix_texts(fields: dict[str, str], lang: str, source: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The same fields with misspelled words corrected. `source` is the original they were
    translated from. Never fails: a text that can't be checked comes back as it was."""
    try:
        fixed = await _fix(dict(fields), lang, source)
    except Exception:
        logger.exception(f"Proofread {lang}: unexpected error")
        return fields
    if fixed.changes:
        logger.info(f"Proofread {lang}: {_listed(fixed.changes)}")
    return fixed.fields


def _listed(changes: list[tuple[str, str]]) -> str:
    return "; ".join(f"{old} → {new}" for old, new in dict.fromkeys(changes))


# --- texts already in the database -------------------------------------------------------------

STATE_KEY = "proofread"
RULES = 3          # raise it after a change to the rules above, and every text is checked again
TABLES = {"articles": ("title", "body"), "events": ("title", "description"), "experts": ("bio",)}
FIRST_CHECK, CHECK_EVERY = 60, 3600          # seconds; the first one waits for the catalogue
KEEP_CHANGES = 500


def _version(row: dict, names: tuple) -> str:
    texts = [RULES, [row.get(n) for n in names], row.get("translations") or {}]
    return hashlib.sha256(json.dumps(texts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


async def _fix_row(row: dict, names: tuple) -> tuple[dict, list[dict], bool]:
    """(changed columns, changes, complete) for one row in all its languages."""
    from translation import ATTRIBUTION_FOOTER_RE      # translation imports this module

    async def fix(texts: dict, lang: str, source: Optional[dict]) -> Fixed:
        credits = {n: m.group() for n in names if (m := ATTRIBUTION_FOOTER_RE.search(texts.get(n) or ""))}
        bare = {n: (texts.get(n) or "").removesuffix(credits.get(n, "")) for n in names if texts.get(n)}
        done = await _fix(bare, lang, source)
        return Fixed({n: t + credits.get(n, "") for n, t in done.fields.items()}, done.changes, done.complete)

    lang = row.get("language") or "ru"
    own = await fix(row, lang, None)
    values = {n: t for n, t in own.fields.items() if t != row.get(n)}
    translations = dict(row.get("translations") or {})
    others = [code for code in translations if isinstance(translations[code], dict) and code != lang]
    results = await asyncio.gather(*(fix(translations[code], code, own.fields) for code in others))
    for code, done in zip(others, results):
        translations[code] = {**translations[code], **done.fields}
    if translations != (row.get("translations") or {}):
        values["translations"] = translations
    changes = [{"lang": code, "old": old, "new": new} for code, done in zip([lang, *others], [own, *results])
               for old, new in dict.fromkeys(done.changes)]
    return values, changes, all(done.complete for done in (own, *results))


def _save_row(table: str, row: dict, names: tuple, values: dict) -> bool:
    """False if somebody changed the texts while they were being checked."""
    sb = get_supabase()
    now = sb.table(table).select("*").eq("id", row["id"]).execute().data
    if not now or _version(now[0], names) != _version(row, names):
        return False
    return bool(sb.table(table).update(values).eq("id", row["id"]).execute().data)


def _load_state() -> dict:
    rows = get_supabase().table("app_state").select("value").eq("key", STATE_KEY).execute().data
    return {"checked": {}, "changes": [], **((rows[0].get("value") if rows else None) or {})}


def _save_state(state: dict) -> None:
    get_supabase().table("app_state").upsert(
        {"key": STATE_KEY, "value": state, "updated_at": datetime.now(timezone.utc).isoformat()},
        on_conflict="key").execute()


async def check_all() -> int:
    """Check every text that is new or changed since the last time. Returns the number of corrected rows."""
    from content_routes import _fetch_all

    state = await asyncio.to_thread(_load_state)
    corrected = 0
    for table, names in TABLES.items():
        rows = await asyncio.to_thread(lambda: _fetch_all(get_supabase(), table, "*"))
        for row in sorted(rows, key=lambda r: str(r.get("created_at")), reverse=True):
            key = f"{table}/{row['id']}"
            if state["checked"].get(key) == _version(row, names):
                continue
            try:
                values, changes, complete = await _fix_row(row, names)
                if values:
                    if not await asyncio.to_thread(_save_row, table, row, names, values):
                        continue                         # edited meanwhile: next time
                    corrected += 1
                    for c in changes:
                        logger.info(f"Proofread {key} {c['lang']}: {c['old']} → {c['new']}")
                    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    state["changes"] = (state["changes"] + [{"at": at, "row": key, **c} for c in changes])[-KEEP_CHANGES:]
                if complete:
                    state["checked"][key] = _version({**row, **values}, names)
                await asyncio.to_thread(_save_state, state)
            except Exception as e:
                logger.error(f"Proofread {key}: {type(e).__name__}: {e}")
    return corrected


async def _loop() -> None:
    await asyncio.sleep(FIRST_CHECK)
    while True:
        try:
            logger.info(f"Proofread: check finished, {await check_all()} text(s) corrected")
        except Exception as e:
            logger.error(f"Proofread: check failed: {type(e).__name__}: {e}")
        await asyncio.sleep(CHECK_EVERY)


_task: Optional[asyncio.Task] = None


def start_text_check() -> None:
    """Hook for main's startup."""
    global _task
    if os.environ.get("TEXT_CHECK", "on").strip().lower() in ("off", "0", "false", "no"):
        logger.info("Text check disabled by TEXT_CHECK")
        return
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())
