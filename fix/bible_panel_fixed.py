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
    has been reached, so you can follow while Self reads. The pace is an estimate
    (Self's voice gives no timing), so use SLOWER / FASTER, PAUSE, or click any
    verse to jump the highlight there.
  * ILLUSTRATIONS: public-domain art from Wikimedia Commons appears beside the
    text. Self can pass a short "scene" phrase (e.g. "Annunciation painting
    Gabriel Mary") so the pictures match the passage.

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
PLUGIN_VERSION = "3.0-voice-sync"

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
MAX_ART = 4
AUDIO_RATE = 24000                # Updated from 16000 to 24000 per engineer request.
PLAY_LATENCY = 0.08               # Updated from 0.15 to 0.08 to minimize audio playback lag.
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
_current: dict | None = None   # what a FRESHly opened window should show
_show_id = 0
_last_poll = 0.0
_opened_at = 0.0
_proc = None
_profile_dir = ""
_player = None
_art_cache: dict = {}
_voice = {"t0": 0.0, "gen": 0.0, "text_g": 0.0}   # playback clock for voice sync
_hooked_at = 0.0                  # last time Self's main code called audio()/heard()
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


def _payload(data: dict, tr: str, greeting: str = "") -> dict:
    global _show_id
    verses = data.get("verses") or []
    asked = str(data.get("_asked") or data.get("reference") or "")
    whole_chapter = ":" not in (data.get("reference") or asked)
    with _lock:
        _show_id += 1
        sid = _show_id
    return {
        "id": sid,
        "reference": data.get("reference") or asked,
        "translation": str(data.get("translation_name") or tr).upper(),
        "tr": tr,
        "greeting": greeting,
        "book": str(verses[0].get("book_name", "")) if verses else "",
        "chapter": int(verses[0].get("chapter", 0) or 0) if (verses and whole_chapter) else 0,
        "verses": [{"n": v.get("verse"),
                    "text": re.sub(r"\s+", " ", str(v.get("text", ""))).strip()} for v in verses],
        "follow": {"start": 0, "end": 0},
        "sync": False,
        "art": [],
    }


def _daily_ref() -> str:
    return DAILY[datetime.date.today().toordinal() % len(DAILY)]


# --------------------------------------------------------------------------
# Illustrations (Wikimedia Commons, public-domain / freely licensed pictures)
# --------------------------------------------------------------------------
def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(s or ""))).strip()


def _illustrations(scene: str) -> list[dict]:
    scene = re.sub(r"[^A-Za-z0-9 ,.'\-]", " ", str(scene or ""))[:80].strip()
    if not scene:
        return []
    with _lock:
        hit = _art_cache.get(scene.lower())
    if hit is not None:
        return hit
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
        out.append({"src": src, "title": title[:90], "credit": (lic + " \u00b7 Wikimedia Commons")[:60]})
        if len(out) >= MAX_ART:
            break
    with _lock:
        _art_cache[scene.lower()] = out
    return out


def _art_job(payload: dict, scene: str) -> None:
    """Fetch pictures in the background and send them to the open window."""
    try:
        scene = scene or f"{payload.get('book', '')} biblical painting".strip()
        items = _illustrations(scene)
    except Exception:  # noqa: BLE001 - pictures are optional
        items = []
    if items:
        payload["art"] = items
        _push(cmd="art", id=payload["id"], items=items)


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
                try:
                    payload["art"] = _illustrations(f"{payload['book']} biblical painting")
                except Exception:  # noqa: BLE001
                    payload["art"] = []
                return self._send(200, json.dumps(payload).encode("utf-8"))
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
        del _log[:-40]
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
                 "--no-first-run", "--no-default-browser-check", "--disable-extensions"],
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
            scene: str = "", greeting: str = "") -> dict:
    """Show an already-fetched bible-api result and start the follow-along highlight
    from verse index `start` up to (not including) `end`. end=0 means no highlight."""
    payload = _payload(data, tr, greeting)
    n = len(payload["verses"])
    payload["follow"] = {"start": max(0, start), "end": n if end is None else max(0, min(n, end))}
    _ensure_window()
    _push(cmd="show", data=payload)
    threading.Thread(target=_raise_window, daemon=True).start()
    threading.Thread(target=_art_job, args=(payload, scene), daemon=True).start()
    return payload


def _show(ref: str, tr: str, greeting: str = "", follow: bool = True, scene: str = "") -> dict:
    _ensure_window()
    _push(cmd="loading", label=ref.upper())
    try:
        data = _fetch_api(ref, tr)
    except LookupError as e:
        _push(cmd="error", msg=str(e))
        raise
    return present(data, tr, 0, None if follow else 0, scene, greeting)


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
    global _hooked_at
    now = time.time()
    _hooked_at = now
    with _lock:
        if now > _voice["t0"] + _voice["gen"] + 0.4:            # the last speech has finished playing
            _voice.update(t0=now + PLAY_LATENCY, gen=0.0, text_g=0.0)
        _voice["gen"] += max(0, int(nbytes)) / (2.0 * rate)


def heard(text: str) -> None:
    global _hooked_at
    words = str(text or "").split()
    if not words:
        return
    now = time.time()
    _hooked_at = now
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
    _bible('audio', len(audio_bytes))  # Call to add audio length tracking for synchronous playback
    _bible('heard', text)  # Call to track the spoken text for synchronization


def speech_end(interrupted: bool = False) -> None:
    global _hooked_at
    _hooked_at = time.time()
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
        data = _show(_daily_ref(), DEFAULT_TR, "GOOD MORNING")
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
        "(action=morning, time='6:30', or enabled=false). Always pass `scene`: a short image "
        "search phrase for a picture that matches the passage, e.g. 'Annunciation painting "
        "Gabriel Mary' for Luke 1 or 'Creation of Adam' for Genesis 2. To READ aloud, EXPLAIN or "
        "PREACH, also use bible_preacher. Examples: 'show me John 3 on screen', 'put Psalm 23 "
        "up', 'show the verse of the day', 'set a morning verse at 6:30', 'close the scripture'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "show, daily, morning or close."},
            "reference": {"type": "STRING", "description": "Bible reference, e.g. 'John 3' or 'Psalm 23:1-6'."},
            "translation": {"type": "STRING", "description": "web (default), kjv or bbe."},
            "scene": {"type": "STRING", "description": "Short image search phrase for an illustration of this passage, e.g. 'Good Samaritan painting'."},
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
    follow = str(parameters.get("follow") or "true").strip().lower() not in ("false", "no", "off", "0")
    if action == "":
        return "I can show scripture on screen, show the verse of the day, or set a morning verse."
    if action == "close":
        _api.close()
        return "Closing the panel."
    if action == "daily":
        data = _show(_daily_ref(), tr, "VERSE OF THE DAY", follow, scene)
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
        data = _show(ref, tr, "", follow, scene)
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
#art{width:250px;padding:14px 16px 14px 0;overflow:auto;display:none;flex-direction:column;gap:14px}
#art figure{margin:0;border:1px solid rgba(53,182,255,.45);border-radius:4px;overflow:hidden;cursor:zoom-in;
  box-shadow:0 0 24px -12px #35b6ff;animation:fin 1.2s ease both;background:#03101f}
#art .im{height:150px;overflow:hidden}
#art img{width:100%;height:100%;object-fit:cover;display:block;animation:kb 26s ease-in-out infinite alternate}
#art figcaption{font:10px/1.35 'Segoe UI',Arial,sans-serif;letter-spacing:.5px;color:#7fc8ff;padding:6px 8px}
@keyframes kb{from{transform:scale(1.05)}to{transform:scale(1.05)}}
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
const F={on:false,v:0,w:0,end:0,rate:2.4,timer:null,words:[],els:[],sync:false};
const S={flat:[],vstart:[],ptr:0,painted=-1,curV=-1,miss:0,lost:true,paused:false,endAt:0,Q:[]};

async function api(p){const r=await fetch(p+(p.includes('?')?'&':'?')+'t='+T);const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);return j;}
function msg(t,pulse){$('verses').style.display='none';$('art').style.display='none';
  const m=$('msg');m.style.display='block';m.textContent=t;m.className=pulse?'pulse':'';}
function paceTxt(){$('pace').textContent=F.sync?'VOICE SYNC':'PACE '+F.rate.toFixed(1)+' w/s';}

/* ---------- illustrations ---------- */
function okSrc(s){return typeof s==='string'&&s.indexOf('https://upload.wikimedia.org/')===0;}
function renderArt(items){
  const a=$('art');a.replaceChildren();
  (items||[]).filter(i=>okSrc(i.src)).forEach(i=>{
    const f=document.createElement('figure'),box=document.createElement('div'),im=document.createElement('img'),
      c=document.createElement('figcaption');
    box.className='im';im.src=i.src;im.alt=i.title||'';im.referrerPolicy='no-referrer';
    im.onerror=()=>{f.remove();if(!a.children.length)a.style.display='none';};
    c.textContent=(i.title||'')+' \u00b7 '+(i.credit||'');
    box.appendChild(im);f.appendChild(box);f.appendChild(c);
    f.onclick=()=>{$('lbi').src=i.src;$('lb').style.display='flex';};
    a.appendChild(f);});
  a.style.display=a.children.length?'flex':'none';
}
$('lb').onclick=()=>{$('lb').style.display='none';};

/* ---------- follow-along highlight ---------- */
function stopTimer(){clearTimeout(F.timer);F.timer=null;}
function setBtn(){const on=F.sync?!S.paused:F.on;$('pp').innerHTML=on?'&#10073;&#10073; PAUSE':(F.sync?'&#9654; RESUME':'&#9654; FOLLOW');}
function clearMarks(){F.els.forEach(p=>{p.className='v';});
  F.words.forEach(ws=>ws.forEach(s=>{s.className='w';}));}
function enter(i){
  F.els.forEach((p,k)=>{if(k<i&&p.classList.contains('active')){p.className='v reached';}});
  const p=F.els[i];if(p){p.className='v active';
    p.scrollIntoView({behavior:'auto',block:'nearest'});}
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
  if(F.v>=F.end||F.end===0){startFollow(0,F.els.length,200);return;}
  F.on=true;setBtn();tick();
};
function pace(dr){if(F.sync)return;F.rate=Math.max(1,Math.min(5,Math.round((F.rate+dr)*10)/10));paceTxt();}
$('slow').onclick=()=>pace(-0.2);$('fast').onclick=()=>pace(0.2);

/* ---------- voice sync (follows the real voice) ---------- */
const norm=w=>String(w||'').toLowerCase().replace(/[^a-z0-9]/g,'');
function buildFlat(){S.flat=[];S.vstart=[];
  F.words.forEach((ws,v)=>{S.vstart[v]=S.flat.length;ws.forEach((sp,wi)=>S.flat.push({v,wi,k:norm(sp.textContent)}));});}
function resetSync(from){S.ptr=S.vstart[from]||0;S.painted=-1;S.curV=-1;S.miss=0;S.lost=true;S.Q.length=0;S.endAt=0;}
function jumpSync(i){S.ptr=S.vstart[i]||0;S.painted=-1;S.curV=-1;S.lost=true;S.miss=0;clearMarks();}
function paintAt(k){
  if(k<S.painted){clearMarks();S.painted=k-1;S.curV=-1;}
  const was=S.curV;
  for(let i=S.painted+1;i<=k;i++){
    const it=S.flat[i];
    if(it.v!==S.curV){if(S.curV>=0)leave(S.curV);F.els[it.v].className='v active';S.curV=it.v;}
    if(i>0){const pv=S.flat[i-1];if(pv.v===it.v)F.words[pv.v][pv.wi].className='w on';}
    F.words[it.v][it.wi].className='w cur';
  }
  S.painted=k;
  if(S.curV!==was&&F.els[S.curV])F.els[S.curV].scrollIntoView({behavior:'auto',block:'nearest'});
}
function spoke(tok,nxt){
  if(!tok||/^\d+$/.test(tok))return;
  const fl=S.flat,n=fl.length,cur=S.painted>=0?S.painted+1:S.ptr;
  const last=Math.min(n-1,S.lost?n-1:cur+14);
  let found=-1;
  for(let j=cur;j<=last;j++){
    if(fl[j].k!==tok)continue;
    const near=!S.lost&&(j-cur<=2),bi=nxt&&fl[j+1]&&fl[j+1].k===nxt;
    if(near||bi){found=j;break;}
  }
  if(found>=0){if(S.painted<0)S.painted=found-1;paintAt(found);S.miss=0;S.lost=false;}
  else{S.miss++;if(S.miss>=8)S.lost=true;}
}
function enqueue(text,start,end){
  const toks=String(text||'').split(/\s+/).map(norm).filter(Boolean),n=toks.length;if(!n)return;
  const dt=Math.max(1,(end-start)/n);let lastT=S.Q.length?S.Q[S.Q.length-1].t:0;
  toks.forEach((k,i)=>{const t=Math.max(lastT,start+dt*(i+1));lastT=t;S.Q.push({t,k});});
}
function drain(){
  const now=Date.now();
  while(S.Q.length&&S.Q[0].t<=now){const w=S.Q.shift();if(!S.paused)spoke(w.k,S.Q.length?S.Q[0].k:null);}
  if(S.endAt&&now>=S.endAt&&!S.Q.length)S.endAt=0;
}
setInterval(drain,40);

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
  renderArt(d.art);
  const f=d.follow||{start:0,end:0};
  F.sync=false;S.paused=false;buildFlat();resetSync(f.start);paceTxt();
  // Do not auto-scroll or auto-highlight when the passage opens.
  // Real voice transcript chunks (the words command) start synchronization.
  F.end = d.verses ? d.verses.length : 0;S.paused=false; if(f.end>0) startFollow(f.start, f.end, 1500);setBtn();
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
  else if(c.cmd==='words'){S.endAt=0;enqueue(c.text,c.start,c.end);}
  else if(c.cmd==='speech_end'){if(c.interrupted){S.Q.length=0;S.endAt=0;clearMarks();setBtn();}else S.endAt=c.at;}
  else if(c.cmd==='art'){if(cur&&cur.id===c.id){cur.art=c.items;renderArt(c.items);}}
  else if(c.cmd==='close'){try{window.close();}catch(e){}}
}
async function poll(){try{const j=await api('/poll?since='+since);since=j.seq;(j.commands||[]).forEach(exec);}catch(e){}}
$('prev').style.visibility=$('next').style.visibility='hidden';
$('verses').style.display='none';$('msg').style.display='block';
paceTxt();setBtn();setInterval(poll,250);poll();
})();
</script></body></html>
"""
