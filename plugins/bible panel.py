"""
bible_panel.py - Jarvis plugin: holographic scripture panel for Self (v2).

Say:
    "show me John 3 on screen" / "put Psalm 23 up"   -> scripture panel
    "show the verse of the day"                      -> today's verse
    "set a morning verse at 6:30" / "turn it off"    -> opens the panel by itself
    "close the scripture" / "hide"                   -> closes the panel

What the panel does:
  * The whole chapter is shown and scrolls by itself. PREV / NEXT move chapters.
  * FOLLOW-ALONG: the words light up one by one and each verse stays lit once it
    has been reached. With the three voice hooks below, the highlight follows the
    REAL voice (each word lights at the moment it starts being spoken). Without the
    hooks it runs at an estimated pace while a reading is under way. The - / +
    buttons tune it: with voice sync, press + if the highlight LAGS behind the
    voice and - if it runs AHEAD (the setting is remembered). Click any verse to
    jump the highlight there.
  * ILLUSTRATIONS: public-domain art from Wikimedia Commons appears beside the
    text and CHANGES as the reading moves on: the chapter is cut into short
    sections and each gets its own pictures, chosen from the names and images in
    its verses (the panel shows which verses the pictures belong to). Self can
    steer them with a "scene" phrase for the opening picture and a "scenes" list
    such as "1-5=Creation of light painting; 6-13=Garden of Eden painting".

Verses come from bible-api.com and pictures from Wikimedia Commons (both free, no
key). A tiny web server that listens only on this PC (127.0.0.1) serves the page.
Only the morning time is saved, in  ~/.self_bible_morning.json.

bible_preacher.py shows this panel automatically while it reads (see AUTO_PANEL there).

EXACT VOICE SYNC (optional, needs three one-line calls in Self's main code). Without them the
highlight runs at an estimated pace. With them it follows the real voice word by word:
    import sys
    def _bible(name, *a):                         # put this once, near the top
        fn = getattr(sys.modules.get("self_bible_panel_api"), name, None)
        if fn:
            try: fn(*a)
            except Exception: pass
  then in the code that receives Gemini's replies:
    _bible("audio", len(audio_bytes))             # each chunk of voice audio
    _bible("heard", text)                         # each output-transcription text
    _bible("speech_end")                          # on turn complete; _bible("speech_end", True) if interrupted

Install: copy into the  plugins  folder next to bible_preacher.py and restart
Jarvis. No pip installs.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_NAME = "bible_panel"
PLUGIN_VERSION = "4.0-voice-art-sync"

API = "https://bible-api.com/{ref}?translation={tr}"
COMMONS = ("https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search"
           "&gsrnamespace=6&gsrlimit=15&gsrsearch={q}&prop=imageinfo"
           "&iiprop=url|mime|extmetadata&iiurlwidth=520")
TRANSLATIONS = {"web": "web", "kjv": "kjv", "bbe": "bbe", "king james": "kjv",
                "king james version": "kjv", "basic english": "bbe", "modern": "web"}
DEFAULT_TR = "web"
HTTP_TIMEOUT = 8.0
ALIVE_SECONDS = 6.0
BROWSER_FALLBACK_AFTER = 40.0   # seconds to wait for the app window before using a normal browser tab
MAX_ART = 3                       # pictures shown per section
SEC_MAX_VERSES = 5                # a new picture set roughly every 5 verses ...
SEC_MAX_CHARS = 330               # ... or every 330 characters, whichever comes first
AUDIO_RATE = 24000                # Gemini Live speaks 16-bit mono PCM at 24 kHz
PLAY_LATENCY = 0.15               # seconds between audio arriving and coming out of the speakers
SYNC_OFFSET = 0.0                 # seconds: raise it if the highlight runs AHEAD of the voice, lower it (negative) if it LAGS
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".self_bible_morning.json")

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

_lock = threading.Lock()
_server = None
_port = 0
_token = ""
_seq = 0
_log: list[dict] = []          # recent commands, each with a "seq"
_current: dict | None = None   # what a freshly opened window should show
_show_id = 0
_last_poll = 0.0
_opened_at = 0.0
_proc = None
_profile_dir = ""
_player = None
_art_cache: dict = {}
_voice = {"t0": 0.0, "gen": 0.0, "text_g": 0.0}   # playback clock for voice sync
_hooked_at = 0.0                  # last time Self's main code called audio()/heard()
_hooks_seen = False               # True once Self's main code has called any voice hook in this run
_morning = {"enabled": False, "time": "06:30", "last_day": ""}
_sched_started = False


# --------------------------------------------------------------------------
# Bible data
# --------------------------------------------------------------------------
def _tr(raw: str) -> str:
    return TRANSLATIONS.get((raw or "").strip().lower(), DEFAULT_TR)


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


def _clean_ref(ref: str) -> str:
    ref = _norm_ref(ref)
    if not re.fullmatch(r"[A-Za-z0-9 :,.\-\u2013]{1,60}", ref):
        raise LookupError("That doesn't look like a Bible reference. Try John 3 or Psalm 23.")
    return ref


def _fetch_api(ref: str, tr: str) -> dict:
    ref = _clean_ref(ref)
    url = API.format(ref=urllib.parse.quote(ref), tr=urllib.parse.quote(tr))
    req = urllib.request.Request(url, headers={"User-Agent": "JARVIS-Self-BiblePanel/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read(2_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            raise LookupError(f"I couldn't find '{ref}' in the Bible.") from e
        raise
    if not data.get("verses"):
        raise LookupError(f"I couldn't find '{ref}' in the Bible.")
    data["_asked"] = ref
    return data


def _payload(data: dict, tr: str, greeting: str = "", scene: str = "", scenes: str = "",
             est: bool = False, hl: bool = True) -> dict:
    global _show_id
    verses = data.get("verses") or []
    asked = str(data.get("_asked") or data.get("reference") or "")
    whole_chapter = ":" not in (data.get("reference") or asked)
    with _lock:
        _show_id += 1
        sid = _show_id
    book = str(verses[0].get("book_name", "")) if verses else ""
    vlist = [{"n": v.get("verse"),
              "text": re.sub(r"\s+", " ", str(v.get("text", ""))).strip()} for v in verses]
    return {
        "id": sid,
        "reference": data.get("reference") or asked,
        "translation": str(data.get("translation_name") or tr).upper(),
        "tr": tr,
        "greeting": greeting,
        "book": book,
        "chapter": int(verses[0].get("chapter", 0) or 0) if (verses and whole_chapter) else 0,
        "verses": vlist,
        "follow": {"start": 0, "end": 0},
        "sync": False,
        "est": bool(est),            # run the estimated-pace highlight by itself (no voice hooks yet)
        "hl": bool(hl),              # False: never highlight this passage
        "sections": _sections(vlist, scene, scenes, book),
        "fallback": (re.sub(r"\s+", " ", scene).strip() or f"{book} biblical painting".strip()),
    }


def _daily_ref() -> str:
    return DAILY[datetime.date.today().toordinal() % len(DAILY)]


# --------------------------------------------------------------------------
# Scenes and illustrations (Wikimedia Commons, public-domain / freely licensed pictures).
# The passage is cut into short sections. Every section has its own picture search phrase and
# the panel swaps the pictures when the highlight (= the voice) reaches that section.
# --------------------------------------------------------------------------
_STOP_CAPS = set("""the and but then so for he she it they we you his her my your our their who whom whose
what when where why how behold therefore now yet if do let see there this that these those from with out all
as at by in of on or to is are was were be been will shall may not no yes thus also again after before
because while though until unless whoever whatever god lord yahweh jehovah almighty amen selah verily truly
surely indeed lo oh hear listen blessed woe said says answered replied came went peace grace""".split())

_IMAGERY = set("""shepherd sheep lamb flock sea boat ship fish fishermen nets net bread wine vine vineyard
cross crucified tomb star stars angel angels mountain mountains dove throne ark flood rainbow serpent snake
garden desert wilderness fire storm wind sword crown king harp lion giant well river baptized manger sower
seed feast wedding blind leper lame widow camel tower wall chariot horse ladder dream sun moon heaven olive
harvest chains prison temple altar sacrifice priest prophet cloud pillar manna whale""".split())


def _terms(text: str) -> tuple[dict, dict]:
    """Names (capitalised words) and picture words found in some verses, with a weight."""
    names: dict[str, float] = {}
    imgs: dict[str, float] = {}
    for m in re.finditer(r"[A-Za-z][A-Za-z’'\-]*", text):
        base = re.sub(r"[’']s$", "", m.group(0)).strip("-'’")
        low = base.lower()
        if len(base) < 3:
            continue
        if base[0].isupper():
            if base.isupper() or low in _STOP_CAPS:
                continue
            prev = text[:m.start()].rstrip()[-1:]
            w = 0.35 if (prev == "" or prev in ".?!:;\"“”") else 1.0   # sentence starts are weak evidence
            names[base] = names.get(base, 0.0) + w
        elif low in _IMAGERY:
            imgs[low] = imgs.get(low, 0.0) + 1.0
    return names, imgs


def _auto_scenes(texts: list[str]) -> list[str]:
    """One picture search phrase per section. A name that is in every section ranks lower than one
    that is special to this section, so the pictures actually change as the story moves on."""
    per = [_terms(t) for t in texts]
    df_n: dict[str, int] = {}
    df_i: dict[str, int] = {}
    for names, imgs in per:
        for k in names:
            df_n[k] = df_n.get(k, 0) + 1
        for k in imgs:
            df_i[k] = df_i.get(k, 0) + 1
    out = []
    for names, imgs in per:
        nm = sorted(names, key=lambda k: -(names[k] / df_n[k]))[:3]
        im = sorted(imgs, key=lambda k: -(imgs[k] / df_i[k]))[:2]
        words = nm + im
        out.append((" ".join(words) + " painting") if words else "")
    return out


def _parse_scenes(raw: str) -> list[tuple[int, int, str]]:
    """'1-5=Creation painting; 6-13=Garden of Eden painting' -> [(1, 5, ...), (6, 13, ...)]"""
    out = []
    for part in re.split(r"[;\n|]+", str(raw or "")):
        m = re.match(r"\s*(?:verses?\s*)?(\d+)\s*(?:[-–]|to)?\s*(\d+)?\s*[=:]\s*(.+?)\s*$", part, re.I)
        if not m:
            continue
        a = int(m.group(1))
        b = int(m.group(2) or a)
        ph = re.sub(r"[^A-Za-z0-9 ,.'\-]", " ", m.group(3)).strip()[:80]
        if ph and a <= b:
            out.append((a, b, ph))
    return out[:40]


def _sections(verses: list[dict], scene: str, scenes: str, book: str) -> list[dict]:
    """Cut the verses into sections: [{"a": first verse index, "b": last verse index, "scene": phrase}]."""
    n = len(verses)
    if not n:
        return []
    explicit = _parse_scenes(scenes)
    texts = [str(v.get("text", "")) for v in verses]

    def ex_of(i: int):
        try:
            num = int(verses[i].get("n"))
        except (TypeError, ValueError):
            return None
        for k, (a, b, _p) in enumerate(explicit):
            if a <= num <= b:
                return k
        return None

    groups = []
    i = 0
    while i < n:
        k = ex_of(i)
        j = i
        if k is not None:                                   # a range Self chose: keep it together
            while j + 1 < n and ex_of(j + 1) == k:
                j += 1
        else:
            size, cnt = len(texts[i]), 1
            while (j + 1 < n and ex_of(j + 1) is None and cnt < SEC_MAX_VERSES and size < SEC_MAX_CHARS):
                j += 1
                cnt += 1
                size += len(texts[j])
        groups.append((i, j, k))
        i = j + 1
    auto = _auto_scenes([" ".join(texts[a:b + 1]) for a, b, _k in groups])
    scene = re.sub(r"\s+", " ", str(scene or "")).strip()
    fb = scene or f"{book} biblical painting".strip()
    secs = []
    for gi, (a, b, k) in enumerate(groups):
        if k is not None:
            ph = explicit[k][2]
        elif gi == 0 and scene:                             # Self knows the opening scene best
            ph = scene
        else:
            ph = auto[gi] or fb
        secs.append({"a": a, "b": b, "scene": ph})
    return secs


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(s or ""))).strip()


def _commons(scene: str) -> list[dict]:
    q = urllib.parse.quote(scene + " filetype:bitmap")
    req = urllib.request.Request(COMMONS.format(q=q), headers={"User-Agent": "JARVIS-Self-BiblePanel/2.0"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read(1_500_000).decode("utf-8", "replace"))
    pages = sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    out: list[dict] = []
    for p in pages:
        info = (p.get("imageinfo") or [{}])[0]
        src = str(info.get("thumburl") or "")
        if not src.startswith("https://upload.wikimedia.org/") or info.get("mime") not in ("image/jpeg", "image/png"):
            continue
        meta = info.get("extmetadata") or {}
        lic = _strip_tags((meta.get("LicenseShortName") or {}).get("value", ""))
        if not re.match(r"(public domain|pd|cc0|cc by|cc-by)", lic, re.I):
            continue
        title = re.sub(r"^File:|\.(jpe?g|png)$", "", str(p.get("title", "")), flags=re.I).replace("_", " ")
        out.append({"src": src, "title": title[:90], "credit": (lic + " · Wikimedia Commons")[:60]})
        if len(out) >= MAX_ART:
            break
    return out


def _illustrations(scene: str) -> list[dict]:
    scene = re.sub(r"[^A-Za-z0-9 ,.'\-]", " ", str(scene or ""))
    scene = re.sub(r"\s+", " ", scene)[:80].strip()
    if not scene:
        return []
    key = scene.lower()
    with _lock:
        hit = _art_cache.get(key)
    if hit is not None:
        return hit
    out = _commons(scene)
    words = scene.split()
    if not out and len(words) > 3:                          # too specific: try the first two words
        out = _commons(" ".join(words[:2] + ["painting"]))
    with _lock:
        _art_cache[key] = out
    return out


# --------------------------------------------------------------------------
# Local server (127.0.0.1 only, token protected)
# --------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    server_version = "SelfBiblePanel/2.0"

    def log_message(self, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        global _last_poll
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return self._send(403, b"forbidden", "text/plain")
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if not secrets.compare_digest(q.get("t", [""])[0], _token):
            return self._send(403, b"forbidden", "text/plain")
        try:
            if u.path == "/":
                return self._send(200, PAGE.replace("__TOKEN__", _token).encode("utf-8"), "text/html")
            if u.path == "/poll":
                try:
                    since = int(q.get("since", ["-1"])[0])
                except ValueError:
                    since = -1
                with _lock:
                    _last_poll = time.time()
                    if since < 0:                       # new window: send the current state only
                        cmds = [_current] if _current else []
                    else:
                        cmds = [c for c in _log if c["seq"] > since]
                    body = {"commands": cmds, "seq": _seq}
                return self._send(200, json.dumps(body).encode("utf-8"))
            if u.path == "/api/passage":                # PREV / NEXT chapter buttons
                tr = _tr(q.get("tr", [""])[0])
                payload = _payload(_fetch_api(q.get("ref", [""])[0], tr), tr)
                return self._send(200, json.dumps(payload).encode("utf-8"))
            if u.path == "/api/art":                    # pictures for one section of the reading
                items = _illustrations(q.get("scene", [""])[0])
                return self._send(200, json.dumps({"items": items}).encode("utf-8"))
            if u.path == "/api/close":
                self._send(200, b'{"ok":true}')
                threading.Thread(target=_close_window, daemon=True).start()
                return
            return self._send(404, b"not found", "text/plain")
        except LookupError as e:
            return self._send(404, json.dumps({"error": str(e)}).encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            return self._send(502, json.dumps({"error": type(e).__name__}).encode("utf-8"))


def _ensure_server() -> str:
    global _server, _port, _token
    with _lock:
        if _server is None:
            _token = secrets.token_urlsafe(16)
            _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            _port = _server.server_address[1]
            threading.Thread(target=_server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{_port}/?t={_token}"


def _push(**cmd) -> None:
    """Queue a command for every open window. A window asks for what it has not seen yet,
    so two windows can never steal commands from each other."""
    global _seq, _current
    with _lock:
        _seq += 1
        cmd["seq"] = _seq
        _log.append(cmd)
        del _log[:-600]
        if cmd["cmd"] in ("show", "loading", "error"):
            _current = cmd
        elif cmd["cmd"] == "close":
            _current = None


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------
def _browser_exe():
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    for p in (rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
              rf"{pf}\Microsoft\Edge\Application\msedge.exe",
              rf"{pf}\Google\Chrome\Application\chrome.exe",
              rf"{pf86}\Google\Chrome\Application\chrome.exe",
              rf"{local}\Google\Chrome\Application\chrome.exe"):
        if p and os.path.exists(p):
            return p
    for name in ("msedge", "chrome", "google-chrome", "chromium"):
        w = shutil.which(name)
        if w:
            return w
    return None


def _open_window(url: str) -> None:
    global _proc, _profile_dir
    exe = _browser_exe()
    if exe:
        if not _profile_dir:               # a fixed folder: the slow first-run setup only happens once
            _profile_dir = os.path.join(tempfile.gettempdir(), "self_bible_profile_v2")
        try:
            _proc = subprocess.Popen(
                [exe, f"--app={url}", f"--user-data-dir={_profile_dir}",
                 "--window-size=980,720", "--window-position=80,50",
                 "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                 # a covered window must not slow its timers, or the highlight stutters behind the voice
                 "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                 "--disable-backgrounding-occluded-windows"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            _proc = None
    webbrowser.open(url)


def _close_window() -> None:
    global _proc, _last_poll, _opened_at
    _push(cmd="close")                     # the page closes itself (this always works)
    time.sleep(1.2)
    if _proc is not None and _proc.poll() is None:
        try:
            _proc.terminate()              # backup in case the page could not close itself
        except Exception:
            pass
    _proc = None
    with _lock:
        _last_poll = 0.0
        _opened_at = 0.0


def _raise_window(wait: float = 10.0) -> None:
    """Windows only: bring the scripture window in front of Self's own window."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        found: list[int] = []

        def visit(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    if buf.value.startswith("Scripture"):
                        found.append(int(hwnd))
            return True

        cb = proc_t(visit)
        end = time.time() + wait
        while not found and time.time() < end:
            user32.EnumWindows(cb, 0)
            if not found:
                time.sleep(0.4)
        flags = 0x0001 | 0x0002 | 0x0040          # NOSIZE | NOMOVE | SHOWWINDOW
        for h in found:
            hw = ctypes.c_void_p(h)
            user32.ShowWindow(hw, 9)              # restore if minimised
            user32.SetWindowPos(hw, ctypes.c_void_p(-1), 0, 0, 0, 0, flags)   # topmost
            user32.SetForegroundWindow(hw)
            time.sleep(1.0)
            user32.SetWindowPos(hw, ctypes.c_void_p(-2), 0, 0, 0, 0, flags)   # keep on top, then normal
        print(f"[bible_panel] window raised: {bool(found)}")
    except Exception as e:  # noqa: BLE001
        print(f"[bible_panel] could not raise window: {type(e).__name__}")


def _watchdog(url: str, opened: float) -> None:
    """If the app window never starts talking to us, open the page in the default browser."""
    time.sleep(BROWSER_FALLBACK_AFTER)
    if _last_poll < opened:
        print("[bible_panel] app window did not start; opening in the default browser")
        webbrowser.open(url)


def _ensure_window() -> None:
    global _opened_at
    url = _ensure_server()
    now = time.time()
    if now - _last_poll < ALIVE_SECONDS:
        return                             # a window is already polling: reuse it
    if now - _opened_at < 15 and _last_poll < _opened_at:
        return                             # a window was just opened and is still starting
    _opened_at = now
    print("[bible_panel] opening window")
    _open_window(url)
    threading.Thread(target=_watchdog, args=(url, now), daemon=True).start()


def present(data: dict, tr: str = DEFAULT_TR, start: int = 0, end: int | None = None,
            scene: str = "", greeting: str = "", scenes: str = "", reading: bool = True) -> dict:
    """Show an already-fetched bible-api result. bible_preacher calls this while it reads:
    `start`/`end` are verse indexes (end=None: to the end, end=0: no highlight). With the voice
    hooks wired, the highlight follows Self's real voice; without them it runs at an estimated
    pace. `scene` / `scenes` choose the pictures (see the notes at the top)."""
    n = len(data.get("verses") or [])
    s = max(0, start)
    e = n if end is None else max(0, min(n, end))
    hl = end != 0
    est = bool(reading) and hl and e > s and not _hooks_seen
    payload = _payload(data, tr, greeting, scene, scenes, est=est, hl=hl)
    payload["follow"] = {"start": s, "end": e}
    _ensure_window()
    _push(cmd="show", data=payload)
    threading.Thread(target=_raise_window, daemon=True).start()
    return payload


def _show(ref: str, tr: str, greeting: str = "", follow: bool = True, scene: str = "",
          scenes: str = "", reading: bool = False) -> dict:
    _ensure_window()
    _push(cmd="loading", label=ref.upper())
    try:
        data = _fetch_api(ref, tr)
    except LookupError as e:
        _push(cmd="error", msg=str(e))
        raise
    return present(data, tr, 0, None if follow else 0, scene, greeting, scenes, reading)


# --------------------------------------------------------------------------
# Voice sync. Self's main code calls these three small functions (see the notes at the
# top of this file) so the highlight follows what is ACTUALLY being spoken.
#   audio(nbytes)        every time a chunk of Self's voice audio arrives
#   heard(text)          every time a piece of Self's spoken-text transcript arrives
#   speech_end(interr.)  when Self finishes a turn (or the user interrupts)
# Gemini produces audio faster than it plays, so the transcript runs ahead of the voice.
# To stay in step, each word gets the moment it will be heard, worked out from how much
# audio had been produced when its text arrived.
# --------------------------------------------------------------------------
def audio(nbytes: int, rate: int = AUDIO_RATE) -> None:
    global _hooked_at, _hooks_seen
    now = time.time()
    _hooked_at = now
    _hooks_seen = True
    with _lock:
        if now > _voice["t0"] + _voice["gen"] + 0.4:            # the last speech has finished playing
            _voice.update(t0=now + PLAY_LATENCY, gen=0.0, text_g=0.0)
        _voice["gen"] += max(0, int(nbytes)) / (2.0 * rate)


def heard(text: str) -> None:
    global _hooked_at, _hooks_seen
    words = str(text or "").split()
    if not words:
        return
    now = time.time()
    _hooked_at = now
    _hooks_seen = True
    with _lock:
        playing = _voice["t0"] and now <= _voice["t0"] + _voice["gen"] + 0.4
        if not playing:                                         # text with no audio counted: estimate
            _voice.update(t0=now + PLAY_LATENCY, gen=0.0, text_g=0.0)
        t0, g0, g1 = _voice["t0"], _voice["text_g"], _voice["gen"]
        if g1 - g0 < len(words) / 5.0:                          # audio so far is too short for these words
            g1 = g0 + len(words) / 3.2
        _voice["text_g"] = g1
    _push(cmd="words", text=" ".join(words),
          start=int((t0 + g0 + SYNC_OFFSET) * 1000), end=int((t0 + g1 + SYNC_OFFSET) * 1000))


def speech_end(interrupted: bool = False) -> None:
    global _hooked_at, _hooks_seen
    _hooked_at = time.time()
    _hooks_seen = True
    with _lock:
        at = _voice["t0"] + _voice["gen"] + SYNC_OFFSET + 0.3
        if interrupted:
            _voice.update(t0=0.0, gen=0.0, text_g=0.0)
    _push(cmd="speech_end", at=int(at * 1000), interrupted=bool(interrupted))


# Other plugins (bible_preacher) find the panel through this shared name, so it
# works no matter how Jarvis imports plugin files.
_api = sys.modules.setdefault("self_bible_panel_api", types.ModuleType("self_bible_panel_api"))
_api.present = present
_api.audio = audio
_api.heard = heard
_api.speech_end = speech_end
_api.close = lambda: threading.Thread(target=_close_window, daemon=True).start()


# --------------------------------------------------------------------------
# Morning verse
# --------------------------------------------------------------------------
def _load_config() -> None:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        _morning["enabled"] = bool(cfg.get("enabled"))
        t = str(cfg.get("time", "06:30"))
        if re.fullmatch(r"\d{2}:\d{2}", t):
            _morning["time"] = t
    except Exception:
        pass


def _save_config() -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"enabled": _morning["enabled"], "time": _morning["time"]}, f)
    except Exception:
        pass


def _parse_time(text: str):
    """'6:30', '06:30', '7', '7am', '6:30 pm' -> 'HH:MM' or None."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\s*", str(text or "").lower())
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "")
    if ap.startswith("p") and h < 12:
        h += 12
    if ap.startswith("a") and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def _try_speak(text: str) -> None:
    """Best effort: speak through Self if its player object offers a speak method."""
    p = _player
    if p is None:
        return
    for name in ("speak", "say", "say_text", "tts_speak"):
        fn = getattr(p, name, None)
        if callable(fn):
            try:
                fn(text)
                return
            except Exception:
                continue


def _morning_fire() -> None:
    try:
        data = _show(_daily_ref(), DEFAULT_TR, "GOOD MORNING", reading=True)
        text = " ".join(v["text"] for v in data["verses"])[:600]
        _try_speak(f"Good morning. Here is your verse for today. {data['reference']}. {text}")
    except Exception:
        pass


def _scheduler() -> None:
    while True:
        try:
            now = datetime.datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (_morning["enabled"] and now.strftime("%H:%M") == _morning["time"]
                    and _morning["last_day"] != today):
                _morning["last_day"] = today
                _morning_fire()
        except Exception:
            pass
        time.sleep(20)


def _start_scheduler() -> None:
    global _sched_started
    if _sched_started:
        return
    _sched_started = True
    _load_config()
    threading.Thread(target=_scheduler, daemon=True).start()


_start_scheduler()


# --------------------------------------------------------------------------
# Plugin entry point
# --------------------------------------------------------------------------
ACTIONS = {
    "show": "show", "display": "show", "open": "show", "screen": "show", "panel": "show",
    "read": "show", "passage": "show", "verse": "show", "reopen": "show",
    "daily": "daily", "verse_of_the_day": "daily", "today": "daily",
    "morning": "morning", "schedule": "morning", "set_morning": "morning", "alarm": "morning",
    "close": "close", "hide": "close", "dismiss": "close", "stop": "close",
}

PLUGIN = {
    "name": "bible_panel",
    "description": (
        "Shows Bible scripture on screen in a holographic panel. The panel shows the WHOLE chapter, "
        "scrolls by itself, lights up each word and verse as it is read, shows illustrations "
        "(public-domain art) beside the text, and has PREV/NEXT chapter buttons. You never need "
        "to scroll it. Use it when the user asks to SEE a verse or chapter on screen "
        "(action=show, reference='John 3' or 'Psalm 23:1-6'), the verse of the day (action=daily), "
        "to close it (action=close), or to set or turn off an automatic morning verse "
        "(action=morning, time='6:30', or enabled=false). The pictures change as the reading moves "
        "on. Always pass `scene`: a short image search phrase for the OPENING picture, e.g. "
        "'Annunciation painting Gabriel Mary' for Luke 1 or 'Creation of Adam' for Genesis 2. For a "
        "chapter with several different scenes also pass `scenes`, e.g. "
        "'1-5=Creation of light painting; 6-13=Garden of Eden painting'. To READ aloud, EXPLAIN or "
        "PREACH, also use bible_preacher. Examples: 'show me John 3 on screen', 'put Psalm 23 "
        "up', 'show the verse of the day', 'set a morning verse at 6:30', 'close the scripture'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "show, daily, morning or close."},
            "reference": {"type": "STRING", "description": "Bible reference, e.g. 'John 3' or 'Psalm 23:1-6'."},
            "translation": {"type": "STRING", "description": "web (default), kjv or bbe."},
            "scene": {"type": "STRING", "description": "Short image search phrase for the opening illustration of this passage, e.g. 'Good Samaritan painting'."},
            "scenes": {"type": "STRING", "description": "Optional: different pictures for different verses, as 'verses=phrase' pairs separated by semicolons, e.g. '1-5=Creation of light painting; 6-13=Garden of Eden painting'."},
            "follow": {"type": "STRING", "description": "'false' to show the text without the word-by-word highlight. Default is on."},
            "time": {"type": "STRING", "description": "For morning: time of day such as '6:30' or '7am'."},
            "enabled": {"type": "STRING", "description": "For morning: 'true' to turn on, 'false' to turn off."},
        },
        "required": ["action"],
    },
}


def _run(parameters: dict) -> str:
    raw = str(parameters.get("action") or "").strip().lower().replace(" ", "_").replace("-", "_")
    action = ACTIONS.get(raw) or ("show" if parameters.get("reference") else "")
    ref = str(parameters.get("reference") or "").strip()
    tr = _tr(str(parameters.get("translation") or ""))
    scene = str(parameters.get("scene") or "").strip()
    scenes = str(parameters.get("scenes") or "").strip()
    follow = str(parameters.get("follow") or "true").strip().lower() not in ("false", "no", "off", "0")
    if action == "":
        return "I can show scripture on screen, show the verse of the day, or set a morning verse."
    if action == "close":
        _api.close()
        return "Closing the panel."
    if action == "daily":
        data = _show(_daily_ref(), tr, "VERSE OF THE DAY", follow, scene, scenes)
    elif action == "morning":
        off = str(parameters.get("enabled") or "").strip().lower() in ("false", "no", "off", "0")
        t = _parse_time(str(parameters.get("time") or ""))
        if off:
            _morning["enabled"] = False
            _save_config()
            return "Morning verse is off."
        if t is None and not _morning["enabled"] and not parameters.get("time"):
            return "What time should I show your morning verse? For example 6:30."
        if t:
            _morning["time"] = t
        _morning["enabled"] = True
        _morning["last_day"] = ""
        _save_config()
        return (f"Done. I'll open your morning verse every day at {_morning['time']} "
                "while Jarvis is running.")
    else:
        if not ref:
            return "Which verse or chapter should I put on screen?"
        data = _show(ref, tr, "", follow, scene, scenes)
    text = " ".join(v["text"] for v in data["verses"])[:400]
    return (f"On screen now: {data['reference']} ({data['translation']}), all {len(data['verses'])} "
            f"verses. {text}\n\n"
            "INSTRUCTION: Tell the user it is on screen. The panel scrolls and highlights by "
            "itself as the reading goes, so never ask the user to scroll. Read it aloud only if "
            "they asked (use bible_preacher with action=read).")


def run(parameters: dict, player=None, session_memory=None) -> str:
    global _player
    if player is not None:
        _player = player
    try:
        return _run(parameters or {})
    except LookupError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - run() must never raise
        return f"The scripture panel hit a problem ({type(e).__name__}). Check your internet."


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Scripture</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:radial-gradient(ellipse at 50% 0%,#0b2a52 0%,#050d1f 60%,#02060f 100%);color:#c9e3f7;
  font-family:Georgia,'Times New Roman',serif;display:flex;flex-direction:column;overflow:hidden}
body:before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.35;z-index:5;
  background:repeating-linear-gradient(0deg,rgba(53,182,255,.06) 0 1px,transparent 1px 4px)}
header{padding:16px 26px 8px;display:flex;align-items:flex-end;justify-content:space-between;gap:12px;
  border-bottom:1px solid rgba(53,182,255,.35);box-shadow:0 8px 30px -18px #35b6ff}
.ttl small{display:block;font:11px/1.2 'Segoe UI',Arial,sans-serif;letter-spacing:3px;color:#7fc8ff;margin-bottom:4px}
h1{margin:0;font-size:30px;font-weight:400;letter-spacing:2px;color:#fff;text-shadow:0 0 18px rgba(53,182,255,.8)}
.tr{font:12px 'Segoe UI',Arial,sans-serif;letter-spacing:2px;color:#7fc8ff;text-align:right}
main{flex:1;display:flex;min-height:0}
#verses{flex:1;overflow:auto;padding:18px 24px 120px;font-size:22px;line-height:1.65}
.v{margin:0 0 8px;padding:6px 12px 6px 14px;border-left:3px solid transparent;border-radius:4px;
  opacity:.72;cursor:pointer;transition:opacity .5s,background .5s,border-color .5s,box-shadow .5s,transform .5s}
.v sup{font:11px 'Segoe UI',Arial,sans-serif;color:#35b6ff;margin-right:5px}
.v.reached{opacity:1;border-left-color:rgba(53,182,255,.5);
  background:linear-gradient(90deg,rgba(53,182,255,.12),transparent)}
.v.active{opacity:1;border-left-color:#7fe3ff;transform:translateX(5px);
  background:linear-gradient(90deg,rgba(53,182,255,.30),rgba(53,182,255,.04));
  box-shadow:0 0 30px -12px #35b6ff,inset 0 0 22px -16px #7fe3ff}
.w{transition:color .3s,text-shadow .3s,background .3s;border-radius:3px}
.v.active .w{color:#8fb4d4}
.w.on{color:#fff!important}
.w.cur{color:#fff!important;background:rgba(127,227,255,.30);text-shadow:0 0 14px #7fe3ff,0 0 3px #fff}
#art{width:250px;padding:14px 16px 14px 0;overflow:auto;display:none;flex-direction:column;gap:14px;transition:opacity .3s}
#artlbl{font:10px 'Segoe UI',Arial,sans-serif;letter-spacing:3px;color:#7fe3ff;text-align:center}
#art figure{margin:0;border:1px solid rgba(53,182,255,.45);border-radius:4px;overflow:hidden;cursor:zoom-in;
  box-shadow:0 0 24px -12px #35b6ff;animation:fin 1.2s ease both;background:#03101f}
#art .im{height:150px;overflow:hidden}
#art img{width:100%;height:100%;object-fit:cover;display:block;animation:kb 26s ease-in-out infinite alternate}
#art figcaption{font:10px/1.35 'Segoe UI',Arial,sans-serif;letter-spacing:.5px;color:#7fc8ff;padding:6px 8px}
@keyframes kb{from{transform:scale(1)}to{transform:scale(1.18) translate(-3%,-2%)}}
@keyframes fin{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
footer{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;align-items:center;padding:10px 20px;
  border-top:1px solid rgba(53,182,255,.35)}
footer div{display:flex;gap:8px;align-items:center}
button{font:12px 'Segoe UI',Arial,sans-serif;letter-spacing:2px;color:#9fdcff;background:rgba(10,40,80,.6);
  border:1px solid rgba(53,182,255,.5);padding:8px 12px;cursor:pointer;border-radius:3px}
button:hover{background:rgba(53,182,255,.25);color:#fff}
#pace{font:11px 'Segoe UI',Arial,sans-serif;letter-spacing:2px;color:#7fc8ff;min-width:92px;text-align:center}
#msg{display:none;margin:auto;font:16px 'Segoe UI',Arial,sans-serif;letter-spacing:2px;color:#7fc8ff;text-align:center;padding:30px}
.pulse{animation:p 1.4s infinite}@keyframes p{50%{opacity:.35}}
#lb{display:none;position:fixed;inset:0;background:rgba(2,8,20,.92);z-index:9;align-items:center;justify-content:center;cursor:zoom-out}
#lb img{max-width:92%;max-height:92%;border:1px solid #35b6ff;box-shadow:0 0 50px -10px #35b6ff}
::-webkit-scrollbar{width:8px}::-webkit-scrollbar-thumb{background:rgba(53,182,255,.4);border-radius:4px}
@media(max-width:760px){#art{display:none!important}}
</style></head><body>
<header><div class="ttl"><small id="greet">SCRIPTURE</small><h1 id="ref">READY</h1></div>
<div class="tr" id="tr"></div></header>
<main><div id="msg" class="pulse">Say a verse or chapter and it will appear here.</div>
<div id="verses"></div><aside id="art"></aside></main>
<footer>
<div><button id="prev">&laquo; PREV</button><button id="next">NEXT &raquo;</button></div>
<div><button id="slow">&minus;</button><span id="pace"></span><button id="fast">+</button>
<button id="pp">&#10073;&#10073; PAUSE</button></div>
<div><button id="close">CLOSE</button></div>
</footer>
<div id="lb"><img id="lbi" alt=""></div>
<script>
(function(){
const T="__TOKEN__",$=id=>document.getElementById(id);
let cur=null,since=-1;
const F={on:false,v:0,w:0,end:0,rate:2.4,timer:null,words:[],els:[],sync:false,off:0};
const S={flat:[],vstart:[],ptr:0,painted:-1,curV:-1,res:[],lost:true,paused:false,endAt:0,Q:[],H:[]};
const A={sec:-1,scene:null,has:false,seq:0,swap:0,cache:new Map(),lbl:null};
try{const o=parseFloat(localStorage.getItem('selfBibleOff'));if(isFinite(o))F.off=Math.max(-3,Math.min(3,o));}catch(e){}

async function api(p){const r=await fetch(p+(p.includes('?')?'&':'?')+'t='+T);const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);return j;}
function msg(t,pulse){$('verses').style.display='none';$('art').style.display='none';
  const m=$('msg');m.style.display='block';m.textContent=t;m.className=pulse?'pulse':'';}
function paceTxt(){
  if(F.sync){const l=Math.round(-F.off*10)/10;
    $('pace').textContent='VOICE SYNC '+(l>0?'+':'')+(l===0?'0.0':l.toFixed(1))+'s';}
  else $('pace').textContent='PACE '+F.rate.toFixed(1)+' w/s';
}

/* ---------- illustrations: the pictures change with the section being read ---------- */
function okSrc(s){return typeof s==='string'&&s.indexOf('https://upload.wikimedia.org/')===0;}
function getArt(scene){
  if(!scene)return Promise.resolve([]);
  if(A.cache.has(scene))return A.cache.get(scene);
  const p=api('/api/art?scene='+encodeURIComponent(scene)).then(
    j=>(j.items||[]).filter(i=>okSrc(i.src)),
    ()=>{A.cache.delete(scene);return [];});
  A.cache.set(scene,p);return p;
}
function setLabel(t){if(A.lbl)A.lbl.textContent=t||'';}
function renderArt(items,label){
  const a=$('art');a.replaceChildren();
  A.lbl=document.createElement('div');A.lbl.id='artlbl';A.lbl.textContent=label||'';a.appendChild(A.lbl);
  let n=0;
  (items||[]).filter(i=>okSrc(i.src)).forEach(i=>{
    const f=document.createElement('figure'),box=document.createElement('div'),im=document.createElement('img'),
      c=document.createElement('figcaption');
    box.className='im';im.src=i.src;im.alt=i.title||'';im.referrerPolicy='no-referrer';
    im.onerror=()=>{f.remove();if(a.children.length<=1){a.style.display='none';A.has=false;}};
    c.textContent=(i.title||'')+' · '+(i.credit||'');
    box.appendChild(im);f.appendChild(box);f.appendChild(c);
    f.onclick=()=>{$('lbi').src=i.src;$('lb').style.display='flex';};
    a.appendChild(f);n++;});
  A.has=n>0;a.style.display=n>0?'flex':'none';
}
function swapArt(items,label){
  const a=$('art'),my=++A.swap;
  if(a.style.display!=='flex'){renderArt(items,label);a.style.opacity=1;return;}
  a.style.opacity=0;
  setTimeout(()=>{if(my!==A.swap)return;renderArt(items,label);a.style.opacity=1;},300);
}
$('lb').onclick=()=>{$('lb').style.display='none';};
function secOf(v){const s=cur.sections||[];for(let i=0;i<s.length;i++)if(v>=s[i].a&&v<=s[i].b)return i;return -1;}
function secLabel(i){const s=cur.sections[i],a=cur.verses[s.a],b=cur.verses[s.b];
  if(!a||!b)return '';return a.n===b.n?'VERSE '+a.n:'VERSES '+a.n+'–'+b.n;}
function showSection(v){
  if(!cur||!cur.sections||!cur.sections.length)return;
  const i=secOf(v);if(i<0||i===A.sec)return;A.sec=i;
  const sec=cur.sections[i],lab=secLabel(i);
  if(cur.sections[i+1])getArt(cur.sections[i+1].scene);            // get the next pictures ready
  if(sec.scene===A.scene&&A.has){setLabel(lab);return;}
  const my=++A.seq,fb=cur.fallback;
  getArt(sec.scene).then(it=>it.length?it:getArt(fb)).then(it=>{
    if(my!==A.seq||!cur)return;
    if(!it.length){setLabel(lab);return;}                          // keep the pictures already on screen
    A.scene=sec.scene;swapArt(it,lab);});
}

/* ---------- follow-along highlight ---------- */
function stopTimer(){clearTimeout(F.timer);F.timer=null;}
function setBtn(){const on=F.sync?!S.paused:F.on;$('pp').innerHTML=on?'&#10073;&#10073; PAUSE':(F.sync?'&#9654; RESUME':'&#9654; FOLLOW');}
function clearMarks(){F.els.forEach(p=>{p.className='v';});
  F.words.forEach(ws=>ws.forEach(s=>{s.className='w';}));}
function keepInView(p){
  const box=$('verses');if(!p)return;
  const br=box.getBoundingClientRect(),pr=p.getBoundingClientRect(),h=br.height;
  const top=pr.top-br.top,bot=pr.bottom-br.top;
  if(top<h*0.06||bot>h*0.74)box.scrollTo({top:box.scrollTop+top-h*0.26,behavior:'smooth'});
}
function enter(i){
  F.els.forEach((p,k)=>{if(k<i&&p.classList.contains('active')){p.className='v reached';}});
  const p=F.els[i];if(p){p.className='v active';keepInView(p);}
  showSection(i);
}
function leave(i){const p=F.els[i];if(p)p.className='v reached';
  (F.words[i]||[]).forEach(s=>{s.className='w on';});}
function finish(){F.on=false;stopTimer();setBtn();}
function tick(){
  F.timer=null;if(!F.on||F.sync)return;
  const ws=F.words[F.v];if(!ws){finish();return;}
  if(F.w===0)enter(F.v);
  if(F.w>0)ws[F.w-1].className='w on';
  const sp=ws[F.w];sp.className='w cur';
  let d=1000/F.rate;const t=sp.textContent.trim();
  if(/[.;:!?]$/.test(t))d+=260;else if(/,$/.test(t))d+=120;
  F.w++;
  if(F.w>=ws.length){F.w=0;
    F.timer=setTimeout(()=>{leave(F.v);F.v++;if(F.v>=F.end){finish();return;}tick();},d+380);return;}
  F.timer=setTimeout(tick,d);
}
function startFollow(from,end,delay){
  stopTimer();clearMarks();
  F.v=Math.max(0,from);F.w=0;F.end=Math.min(end,F.els.length);
  if(F.v>=F.end){F.on=false;setBtn();return;}
  F.on=true;setBtn();F.timer=setTimeout(tick,delay);
}
$('pp').onclick=()=>{
  if(!cur)return;
  if(F.sync){S.paused=!S.paused;setBtn();return;}
  if(F.on){F.on=false;stopTimer();setBtn();return;}
  if(F.v>=F.end||F.end===0){startFollow(Math.max(0,S.curV,F.v>0?F.v-1:0),F.els.length,200);return;}
  F.on=true;setBtn();tick();
};
/* - slows the highlight / makes it come later, + speeds it up / makes it come earlier */
function nudge(d){
  if(F.sync){F.off=Math.max(-3,Math.min(3,Math.round((F.off-d)*10)/10));
    try{localStorage.setItem('selfBibleOff',String(F.off));}catch(e){}paceTxt();return;}
  F.rate=Math.max(1,Math.min(5,Math.round((F.rate+d*2)*10)/10));paceTxt();
}
$('slow').onclick=()=>nudge(-0.1);$('fast').onclick=()=>nudge(0.1);

/* ---------- voice sync (follows the real voice) ---------- */
const norm=w=>String(w||'').toLowerCase().replace(/[^a-z0-9]/g,'');
function buildFlat(){S.flat=[];S.vstart=[];
  F.words.forEach((ws,v)=>{S.vstart[v]=S.flat.length;ws.forEach((sp,wi)=>S.flat.push({v,wi,k:norm(sp.textContent)}));});}
function resetSync(from){S.ptr=S.vstart[from]||0;S.painted=-1;S.curV=-1;S.res.length=0;S.lost=true;S.Q.length=0;S.endAt=0;S.H.length=0;}
function jumpSync(i){S.ptr=S.vstart[i]||0;S.painted=-1;S.curV=-1;S.lost=true;S.res.length=0;S.H.length=0;clearMarks();showSection(i);}
function paintAt(k){
  if(k<S.painted){clearMarks();S.painted=k-1;S.curV=-1;}
  const was=S.curV;
  for(let i=S.painted+1;i<=k;i++){
    const it=S.flat[i];if(!it)break;
    if(it.v!==S.curV){if(S.curV>=0)leave(S.curV);F.els[it.v].className='v active';S.curV=it.v;}
    if(i>0){const pv=S.flat[i-1];if(pv.v===it.v)F.words[pv.v][pv.wi].className='w on';}
    F.words[it.v][it.wi].className='w cur';
  }
  S.painted=k;
  if(S.curV!==was&&F.els[S.curV]){keepInView(F.els[S.curV]);showSection(S.curV);}
}
/* One spoken word. While in step, a word close to the pointer moves it. When the place is lost
   (start, jump, or the voice said something that is not in the text) three words in a row
   must match, so a casual "and the" can never throw the highlight to the wrong verse. */
function spoke(tok,nxt){
  if(!tok||/^\d+$/.test(tok))return;
  S.H.push(tok);if(S.H.length>3)S.H.shift();
  const fl=S.flat,n=fl.length;if(!n)return;
  const at=S.painted>=0?S.painted+1:S.ptr;
  let found=-1;
  if(!S.lost){
    const last=Math.min(n-1,at+14);
    for(let j=at;j<=last;j++){
      if(fl[j].k!==tok)continue;
      if(j-at<=2||(nxt&&fl[j+1]&&fl[j+1].k===nxt)){found=j;break;}
    }
  }else if(S.H.length===3){
    let best=1e9;
    for(let j=2;j<n;j++){
      if(fl[j].k===S.H[2]&&fl[j-1].k===S.H[1]&&fl[j-2].k===S.H[0]){
        const d=j>=at?j-at:(at-j)*3;if(d<best){best=d;found=j;}}
    }
    if(found>=0&&found-3>S.painted)S.painted=found-3;           // start painting at the first matched word
  }
  if(found>=0){
    if(S.lost)S.res=[true,true,true];else{S.res.push(true);if(S.res.length>6)S.res.shift();}
    S.lost=false;paintAt(found);}
  else if(!S.lost){                                           // half of the last words not found: place is lost
    S.res.push(false);if(S.res.length>6)S.res.shift();
    if(S.res.length>=5&&S.res.filter(Boolean).length<=3)S.lost=true;}
}
/* Each word is given the moment it STARTS being heard. A word's share of the chunk's time follows
   its length, plus a pause after commas and full stops. */
function enqueue(text,start,end){
  const its=String(text||'').split(/\s+/).filter(Boolean).map(w=>{
    const letters=w.replace(/[^A-Za-z0-9]/g,'').length;
    let wt=Math.max(2,letters+1.5);
    if(/[.!?]["'’”)]*$/.test(w))wt+=3;else if(/[,;:]["'’”)]*$/.test(w))wt+=1.5;
    return {k:norm(w),wt};}).filter(x=>x.k);
  if(!its.length)return;
  const tot=its.reduce((s,x)=>s+x.wt,0),span=Math.max(1,end-start);
  let acc=0,lastT=S.Q.length?S.Q[S.Q.length-1].t:0;
  its.forEach(x=>{const t=Math.max(lastT,start+span*acc/tot);acc+=x.wt;lastT=t;S.Q.push({t,k:x.k});});
}
function drain(){
  const now=Date.now()-F.off*1000;
  while(S.Q.length&&S.Q[0].t<=now){const w=S.Q.shift();if(!S.paused)spoke(w.k,S.Q.length?S.Q[0].k:null);}
  if(S.endAt&&now>=S.endAt&&!S.Q.length)S.endAt=0;
}
setInterval(drain,30);

/* ---------- rendering ---------- */
function render(d){
  cur=d;$('msg').style.display='none';stopTimer();F.on=false;S.Q.length=0;S.endAt=0;S.paused=false;
  const box=$('verses');box.style.display='block';box.replaceChildren();F.els=[];F.words=[];
  $('ref').textContent=(d.reference||'').toUpperCase();$('tr').textContent=d.translation||'';
  $('greet').textContent=d.greeting||'SCRIPTURE';
  (d.verses||[]).forEach((v,i)=>{
    const p=document.createElement('p'),s=document.createElement('sup'),ws=[];
    p.className='v';s.textContent=v.n;p.appendChild(s);
    String(v.text||'').split(/\s+/).filter(Boolean).forEach(w=>{
      const sp=document.createElement('span');sp.className='w';sp.textContent=w;ws.push(sp);
      p.appendChild(sp);p.appendChild(document.createTextNode(' '));});
    p.onclick=()=>{if(F.sync)jumpSync(i);else startFollow(i,F.els.length,150);};
    box.appendChild(p);F.els.push(p);F.words.push(ws);});
  box.scrollTop=0;
  const nav=d.chapter?'visible':'hidden';$('prev').style.visibility=nav;$('next').style.visibility=nav;
  A.sec=-1;A.scene=null;A.seq++;A.swap++;renderArt([],'');$('art').style.opacity=1;
  const f=d.follow||{start:0,end:0};
  F.sync=false;S.paused=false;buildFlat();resetSync(f.start);paceTxt();
  F.end=0;setBtn();
  showSection(f.start||0);
  // Nothing is highlighted just because a passage opened. Either Self's real voice starts it (the
  // words command), or, when the voice hooks are not installed, the estimated pace runs by itself
  // while a reading is under way (est).
  if(d.est&&d.hl!==false&&f.end>f.start)startFollow(f.start,f.end,1200);
}
async function load(ref,tr){msg('LOADING '+ref.toUpperCase()+' ...',true);
  try{render(await api('/api/passage?ref='+encodeURIComponent(ref)+'&tr='+encodeURIComponent(tr)));}
  catch(e){msg(String(e.message||e),false);}}
function go(dl){if(!cur||!cur.chapter)return;const c=cur.chapter+dl;if(c<1)return;load(cur.book+' '+c,cur.tr||'web');}
$('prev').onclick=()=>go(-1);$('next').onclick=()=>go(1);
$('close').onclick=()=>{fetch('/api/close?t='+T).catch(()=>{});};
document.addEventListener('keydown',e=>{
  if(e.key==='ArrowLeft')go(-1);else if(e.key==='ArrowRight')go(1);
  else if(e.key===' '){e.preventDefault();$('pp').click();}
  else if(e.key==='Escape'){if($('lb').style.display==='flex')$('lb').style.display='none';else $('close').click();}});

/* ---------- commands from Self ---------- */
function exec(c){
  if(c.cmd==='loading')msg('LOADING '+(c.label||'')+' ...',true);
  else if(c.cmd==='error')msg(c.msg||'Something went wrong.',false);
  else if(c.cmd==='show')render(c.data||{});
  else if(c.cmd==='words'){
    if(!cur||cur.hl===false)return;
    if(!F.sync){
      const est=F.on;F.sync=true;F.on=false;stopTimer();S.paused=false;
      if(est){clearMarks();resetSync((cur.follow&&cur.follow.start)||0);}   // the estimate was running: start clean
      else{S.lost=true;S.res.length=0;S.H.length=0;S.ptr=S.painted>=0?S.painted:S.ptr;}
      paceTxt();setBtn();}
    S.endAt=0;enqueue(c.text,c.start,c.end);}
  else if(c.cmd==='speech_end'){
    if(c.interrupted){S.Q.length=0;S.endAt=0;F.sync=false;S.paused=false;paceTxt();setBtn();}   // the highlight stays where it was
    else S.endAt=c.at;}
  else if(c.cmd==='close'){try{window.close();}catch(e){}}
}
async function poll(){try{const j=await api('/poll?since='+since);since=j.seq;(j.commands||[]).forEach(exec);}catch(e){}}
$('prev').style.visibility=$('next').style.visibility='hidden';
$('verses').style.display='none';$('msg').style.display='block';
$('slow').title='Slower. With voice sync: the highlight comes later (use if it runs AHEAD of the voice)';
$('fast').title='Faster. With voice sync: the highlight comes earlier (use if it LAGS behind the voice)';
paceTxt();setBtn();setInterval(poll,150);poll();
})();
</script></body></html>
"""
