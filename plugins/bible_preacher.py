"""
bible_preacher.py - Jarvis plugin: read, explain and preach from the Bible.

Say:
    "read John 3:16" / "read Psalm 23"            -> Self reads the passage aloud
    "continue reading" / "next chapter"            -> carries on where it stopped
    "explain Romans 8:28"                          -> meaning, context, how to apply it
    "preach on forgiveness" / "give me a sermon    -> a warm spoken sermon built on real
     on faith" / "preach John 3:16"                   verses, ending with a prayer
    "verse of the day"                             -> a new verse each day
    "read it in KJV"                               -> choose a translation (web, kjv, bbe)

How it works: this plugin fetches the real Bible text (free, no key) from
bible-api.com and hands it to Self together with a short instruction. Self
(Gemini) then reads, explains or preaches it in its own voice, so the verses
are always accurate and nothing extra is needed to call Gemini.

While it reads, it also opens the holographic scripture panel from bible_panel.py
(if that plugin is installed) so the words light up and pictures appear. Set
AUTO_PANEL = False below to turn that off.

Install: copy into the  plugins  folder and restart Jarvis. No pip installs.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime
import json
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
API = "https://bible-api.com/{ref}?translation={tr}"
DEFAULT_TRANSLATION = "web"          # modern English, public domain
TRANSLATIONS = {
    "web": "web", "world english": "web", "modern": "web",
    "kjv": "kjv", "king james": "kjv", "king james version": "kjv",
    "bbe": "bbe", "basic english": "bbe",
}
HTTP_TIMEOUT = 8.0
AUTO_PANEL = True                    # show the scripture panel while reading (needs bible_panel.py)
MAX_CHARS = 2200                     # most text spoken in one go
LENGTHS = {"short": "about 1 minute", "medium": "about 2 to 3 minutes",
           "long": "about 5 minutes"}

# Verses for the "verse of the day" (rotates by date).
DAILY = [
    "Psalm 23:1-3", "Proverbs 3:5-6", "Isaiah 41:10", "Philippians 4:6-7",
    "Joshua 1:9", "Romans 8:28", "Psalm 46:1-3", "John 14:27",
    "Jeremiah 29:11", "Matthew 11:28-30", "Isaiah 40:31", "Psalm 121:1-2",
    "Romans 12:2", "Lamentations 3:22-23", "2 Timothy 1:7", "Psalm 27:1",
    "1 Corinthians 13:4-7", "Galatians 5:22-23", "Psalm 119:105",
    "Ephesians 2:8-9", "Colossians 3:23", "Hebrews 11:1", "James 1:5",
    "1 Peter 5:7", "Micah 6:8", "Psalm 37:4-5", "Matthew 6:33",
    "John 3:16", "Romans 15:13", "Psalm 34:18",
]

# Topics -> verses used as the base of a sermon.
TOPICS = {
    "faith": ["Hebrews 11:1", "Romans 10:17", "Matthew 17:20"],
    "love": ["1 Corinthians 13:4-7", "1 John 4:7-8", "John 15:12-13"],
    "forgiveness": ["Ephesians 4:32", "Colossians 3:13", "Matthew 6:14-15"],
    "hope": ["Romans 15:13", "Lamentations 3:22-23", "Jeremiah 29:11"],
    "fear": ["Isaiah 41:10", "Joshua 1:9", "2 Timothy 1:7"],
    "peace": ["John 14:27", "Philippians 4:6-7", "Isaiah 26:3"],
    "strength": ["Philippians 4:13", "Isaiah 40:31", "Psalm 46:1-3"],
    "wisdom": ["Proverbs 3:5-6", "James 1:5", "Proverbs 9:10"],
    "gratitude": ["1 Thessalonians 5:16-18", "Psalm 100:4-5", "Colossians 3:15-17"],
    "grace": ["Ephesians 2:8-9", "2 Corinthians 12:9", "Titus 2:11"],
    "healing": ["Psalm 147:3", "Jeremiah 17:14", "Isaiah 53:5"],
    "prayer": ["Matthew 6:9-13", "James 5:16", "1 Thessalonians 5:17"],
    "patience": ["Psalm 27:14", "Romans 12:12", "James 1:2-4"],
    "worry": ["1 Peter 5:7", "Philippians 4:6-7", "Matthew 6:34"],
    "salvation": ["John 3:16", "Romans 10:9-10", "Romans 6:23"],
    "purpose": ["Jeremiah 29:11", "Romans 8:28", "Proverbs 19:21"],
    "joy": ["Nehemiah 8:10", "Psalm 16:11", "John 15:11"],
    "comfort": ["Psalm 23:1-4", "Psalm 34:18", "Matthew 11:28-30"],
    "giving": ["Luke 6:38", "2 Corinthians 9:6-8", "Proverbs 3:9-10"],
    "family": ["Joshua 24:15", "Ephesians 6:1-4", "Proverbs 22:6"],
    "work": ["Colossians 3:23", "Proverbs 16:3", "Ecclesiastes 9:10"],
    "trust": ["Proverbs 3:5-6", "Psalm 56:3-4", "Isaiah 26:3"],
}
TOPIC_ALIASES = {
    "anxiety": "worry", "anxious": "worry", "stress": "worry", "worrying": "worry",
    "courage": "fear", "afraid": "fear", "fearless": "fear", "brave": "fear",
    "thankfulness": "gratitude", "thanks": "gratitude", "thankful": "gratitude",
    "forgive": "forgiveness", "forgiving": "forgiveness",
    "loving": "love", "healed": "healing", "sickness": "healing",
    "pray": "prayer", "praying": "prayer", "saved": "salvation", "jesus": "salvation",
    "money": "giving", "generosity": "giving", "tithe": "giving", "tithing": "giving",
    "job": "work", "career": "work", "sadness": "comfort", "grief": "comfort",
    "mourning": "comfort", "happy": "joy", "happiness": "joy", "calm": "peace",
    "faithful": "faith", "believe": "faith", "belief": "faith", "hopeful": "hope",
    "strong": "strength", "marriage": "family", "children": "family",
    "wise": "wisdom", "direction": "purpose", "calling": "purpose",
}

ACTIONS = {
    "read": "read", "read_aloud": "read", "reading": "read", "passage": "read",
    "verse": "read", "scripture": "read",
    "explain": "explain", "explanation": "explain", "meaning": "explain",
    "interpret": "explain", "study": "explain", "teach": "explain",
    "preach": "preach", "sermon": "preach", "message": "preach",
    "pray": "preach", "devotion": "preach", "devotional": "preach",
    "daily": "daily", "verse_of_the_day": "daily", "today": "daily",
    "continue": "continue", "next": "continue", "more": "continue",
    "keep_reading": "continue",
}

_lock = threading.Lock()
_state = {"book": "", "chapter": 0, "idx": 0, "tr": DEFAULT_TRANSLATION}


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
def _translation(raw: str) -> str:
    key = (raw or "").strip().lower()
    return TRANSLATIONS.get(key, DEFAULT_TRANSLATION)


def _norm_ref(ref: str) -> str:
    """Make spoken references usable: 'Luke' -> 'Luke 1', 'John 3 verse 16' -> 'John 3:16',
    'Luke chapter 2' -> 'Luke 2'."""
    r = re.sub(r"\s+", " ", str(ref or "")).strip()
    r = re.sub(r"\bchapter\b", " ", r, flags=re.I)
    r = re.sub(r"(\d)\s*(?:verses?|v\.?)\s*(\d)", r"\1:\2", r, flags=re.I)
    r = re.sub(r"\s+", " ", r).strip()
    if re.fullmatch(r"(?:[1-3]\s*)?[A-Za-z][A-Za-z ]*", r):      # a book name with no chapter
        r += " 1"
    return r


def _fetch_passage(ref: str, tr: str) -> dict:
    ref = _norm_ref(ref)
    url = API.format(ref=urllib.parse.quote(ref.strip()), tr=urllib.parse.quote(tr))
    req = urllib.request.Request(url, headers={
        "User-Agent": "JARVIS-Self-Bible/1.0 (personal assistant)"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read(2_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            raise LookupError(f"I couldn't find '{ref}' in the Bible. "
                              "Try something like John 3:16 or Psalm 23.") from e
        raise
    if not data.get("verses"):
        raise LookupError(f"I couldn't find '{ref}' in the Bible.")
    return data


def _verse_text(v: dict) -> str:
    return re.sub(r"\s+", " ", str(v.get("text", ""))).strip()


def _book_chapter(ref: str):
    """'John 3' -> ('John', 3).  Returns None for 'John 3:16'."""
    m = re.match(r"^\s*((?:[1-3]\s*)?[A-Za-z][A-Za-z ]*?)\s+(\d+)\s*$", ref)
    return (m.group(1).strip(), int(m.group(2))) if m else None


def _spoken_block(verses: list[dict], start: int = 0, limit: int = MAX_CHARS):
    """Join verses from `start` until `limit` characters. Returns (text, next_index)."""
    out, used, i = [], 0, start
    while i < len(verses):
        t = _verse_text(verses[i])
        if out and used + len(t) > limit:
            break
        out.append(t)
        used += len(t) + 1
        i += 1
    return " ".join(out), i


def _panel(data: dict, tr: str, start: int, end: int, scene: str = "") -> None:
    """Show the passage in bible_panel's window. Found through a shared name, so it
    works however Jarvis imports plugins. Silently does nothing if it is missing."""
    if not AUTO_PANEL:
        return
    api = sys.modules.get("self_bible_panel_api")
    present = getattr(api, "present", None)
    if present is None:
        return
    threading.Thread(target=present, args=(data, tr, start, end, scene), daemon=True).start()


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------
def _read(ref: str, tr: str, scene: str = "") -> str:
    bc = _book_chapter(ref)                      # whole chapter -> can be continued
    data = _fetch_passage(ref, tr)
    verses = data["verses"]
    text, nxt = _spoken_block(verses)
    label = data.get("reference") or ref
    _panel(data, tr, 0, nxt, scene)
    if bc:
        with _lock:
            _state.update(book=bc[0], chapter=bc[1], idx=nxt, tr=tr)
    more = ""
    if bc and nxt < len(verses):
        more = " There is more of this chapter. If the user says continue, call this plugin with action=continue."
    elif bc:
        with _lock:
            _state.update(chapter=bc[1] + 1, idx=0)
        more = " That is the end of the chapter. If the user says continue, call this plugin with action=continue to read the next chapter."
    return (f"{label} ({data.get('translation_name') or tr.upper()}): {text}\n\n"
            "INSTRUCTION: Read this passage aloud slowly and reverently, word for word. "
            "Do not add or change any words of scripture." + more)


def _continue(scene: str = "") -> str:
    with _lock:
        book, chapter, idx, tr = (_state["book"], _state["chapter"],
                                  _state["idx"], _state["tr"])
    if not book:
        return "Tell me what to read first, for example 'read John 3'."
    ref = f"{book} {chapter}"
    try:
        data = _fetch_passage(ref, tr)
    except LookupError:
        return "That was the last chapter of this book."
    verses = data["verses"]
    if idx >= len(verses):                       # finished chapter -> next one
        chapter += 1
        idx = 0
        try:
            data = _fetch_passage(f"{book} {chapter}", tr)
        except LookupError:
            return "That was the last chapter of this book."
        verses = data["verses"]
    text, nxt = _spoken_block(verses, idx)
    _panel(data, tr, idx, nxt, scene)
    with _lock:
        _state.update(book=book, chapter=chapter, idx=nxt, tr=tr)
    more = (" There is more. If the user says continue, call action=continue."
            if nxt < len(verses) else
            " That is the end of the chapter. If the user says continue, call action=continue.")
    return (f"{data.get('reference') or ref}: {text}\n\n"
            "INSTRUCTION: Carry on reading aloud slowly and reverently, word for word." + more)


def _passages(refs: list[str], tr: str) -> list[str]:
    def one(r):
        try:
            d = _fetch_passage(r, tr)
            text, _ = _spoken_block(d["verses"], 0, 900)
            return f"{d.get('reference') or r}: {text}"
        except Exception:                        # noqa: BLE001 - skip a failed verse
            return ""
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        return [p for p in ex.map(one, refs) if p]


def _explain(ref: str, tr: str, length: str, scene: str = "") -> str:
    data = _fetch_passage(ref, tr)
    text, _ = _spoken_block(data["verses"])
    label = data.get("reference") or ref
    _panel(data, tr, 0, 0, scene)                # show the text, no read-along highlight
    return (f"{label} ({data.get('translation_name') or tr.upper()}): {text}\n\n"
            "INSTRUCTION: First read the passage briefly, then explain it in simple, warm "
            "language: who is speaking and to whom, the background, what it means, and one "
            f"practical way to apply it today. Keep it {LENGTHS.get(length, LENGTHS['medium'])}. "
            "Quote scripture exactly as given above.")


def _preach(topic: str, ref: str, tr: str, length: str) -> str:
    refs: list[str] = []
    if ref:
        refs = [ref]
    else:
        key = topic.strip().lower()
        if re.search(r"\d", key):                # "preach on John 3:16"
            refs = [topic.strip()]
        else:
            key = TOPIC_ALIASES.get(key, key)
            refs = TOPICS.get(key, [])
    time_hint = LENGTHS.get(length, LENGTHS["medium"])
    base = (f"INSTRUCTION: Preach a warm, encouraging, hopeful sermon{(' on ' + topic) if topic else ''}, "
            f"{time_hint}, written to be spoken aloud (no lists, no headings). Structure: "
            "a short opening that connects with real life, the scripture and what it means, "
            "a short story or everyday example, a clear challenge to the listener, and end "
            "with a short prayer. Speak with a calm, confident, pastoral voice. Quote "
            "scripture exactly as given below and never invent verses.")
    found = _passages(refs, tr) if refs else []
    if not found:
        return (base + " No verses were pre-loaded, so choose 2 or 3 well-known verses that "
                "truly fit the topic and quote them accurately.")
    return "SCRIPTURE (" + tr.upper() + "):\n" + "\n".join(found) + "\n\n" + base


def _daily(tr: str, scene: str = "") -> str:
    ref = DAILY[datetime.date.today().toordinal() % len(DAILY)]
    data = _fetch_passage(ref, tr)
    text, _ = _spoken_block(data["verses"])
    _panel(data, tr, 0, len(data["verses"]), scene)
    return (f"Verse of the day, {data.get('reference') or ref}: {text}\n\n"
            "INSTRUCTION: Read the verse aloud, then add 2 or 3 sentences of encouragement "
            "about what it means for today.")


# --------------------------------------------------------------------------
# Plugin entry point
# --------------------------------------------------------------------------
PLUGIN = {
    "name": "bible_preacher",
    "description": (
        "Reads the Bible aloud, explains scripture, and preaches sermons. ALWAYS use this when "
        "the user asks to read a Bible verse, chapter or passage (action=read, reference="
        "'John 3:16' or 'Psalm 23'), to continue reading or go to the next chapter "
        "(action=continue), to explain what a verse or passage means (action=explain, "
        "reference=...), to preach, give a sermon, devotion or message on a topic or verse "
        "(action=preach, topic='forgiveness' or reference='Romans 8'), or for the verse of the "
        "day (action=daily). Optional: translation (web, kjv or bbe) and length (short, medium "
        "or long) for sermons. Examples: 'read John 3:16', 'continue reading', 'explain Psalm "
        "23', 'preach to me about faith', 'give me a short sermon on hope', 'verse of the day', "
        "'read Genesis 1 in King James'. The result contains the real scripture plus an "
        "INSTRUCTION line: follow that instruction when you speak. While reading, the "
        "scripture panel opens by itself, scrolls, lights up each word and shows pictures, so "
        "never tell the user to scroll."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "description": "read, continue, explain, preach or daily."},
            "reference": {"type": "STRING",
                          "description": "A Bible reference such as 'John 3:16', 'Psalm 23' or '1 Corinthians 13'."},
            "topic": {"type": "STRING",
                      "description": "For preach: a theme such as faith, love, forgiveness, hope, fear, peace, strength, wisdom, gratitude, grace, healing, prayer."},
            "translation": {"type": "STRING",
                            "description": "web (default), kjv or bbe."},
            "length": {"type": "STRING",
                       "description": "For preach/explain: short, medium (default) or long."},
            "scene": {"type": "STRING",
                      "description": "Short image search phrase for a picture that matches the passage, e.g. 'Annunciation painting Gabriel Mary' or 'Good Samaritan painting'. Always include it for read, explain and daily."},
        },
        "required": ["action"],
    },
}


def _run(parameters: dict) -> str:
    raw = str(parameters.get("action") or "").strip().lower().replace(" ", "_").replace("-", "_")
    action = ACTIONS.get(raw)
    ref = _norm_ref(str(parameters.get("reference") or "").strip()) if parameters.get("reference") else ""
    topic = str(parameters.get("topic") or "").strip()
    tr = _translation(str(parameters.get("translation") or ""))
    length = str(parameters.get("length") or "medium").strip().lower()
    scene = str(parameters.get("scene") or "").strip()

    if action is None:                           # guess from what was given
        action = "preach" if topic else "read" if ref else ""
    if action == "":
        return ("I can read the Bible, explain a verse, preach a sermon on a topic, "
                "or give you the verse of the day.")

    if action == "daily":
        return _daily(tr, scene)
    if action == "continue":
        return _continue(scene)
    if action == "read":
        if not ref:
            return "Which verse or chapter should I read? For example, John 3:16 or Psalm 23."
        return _read(ref, tr, scene)
    if action == "explain":
        if not ref:
            return "Which verse or passage should I explain?"
        return _explain(ref, tr, length, scene)
    # preach
    if not (ref or topic):
        return "What should I preach about? For example faith, love, forgiveness or hope."
    return _preach(topic, ref, tr, length)


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        return _run(parameters or {})
    except LookupError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - run() must never raise
        return f"I couldn't reach the Bible right now ({type(e).__name__}). Check your internet."
