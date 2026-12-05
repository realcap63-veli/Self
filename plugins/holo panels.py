"""
holo_panels.py - Jarvis plugin: holographic visual panels for Self.

Say:
    "check my disk space" / "what is using my C drive"       -> read-only disk scan:
                                                                layout, biggest folders
                                                                and files, safe cleanups
    "show me the weather in Ghana" / "weather in Istanbul"   -> weather dashboard
    "check my system" / "system status" / "any problems?"      -> live diagnostics
    "read me the news" / "tech news" / "news about Ghana"      -> browsable, searchable
                                                                 headlines with pictures
                                                                 and videos
    "tell me about the Eiffel Tower" / "search for ..."        -> info panel with
                                                                 a photo gallery

Self opens one app-style window (Edge/Chrome) in a holographic look, fills it
with live data, and speaks a short summary. Everything is free and keyless:
    Weather   Open-Meteo (+ REST Countries to find a country's capital)
    System    this PC (psutil; NVIDIA GPU load if available)
    News      BBC, The Guardian and Sky News RSS feeds (headline pictures) plus
              the YouTube channel feeds of BBC News, Al Jazeera, DW and Sky News
    Info      Wikipedia (summary and pictures)

How it works: a tiny web server that listens only on this PC (127.0.0.1) serves
the page and fetches the data, so the browser never talks to those services
directly. Nothing is saved on disk.

Install: copy into the  plugins  folder and restart Jarvis. No pip installs.
"""
from __future__ import annotations

import concurrent.futures as cf
import email.utils
import html as htmllib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# Data sources. Fixed templates only - the page can never make this server
# fetch an arbitrary address.
# --------------------------------------------------------------------------
UP = {
    "geocode": "https://geocoding-api.open-meteo.com/v1/search?name={q}&count={n}&language=en&format=json",
    "forecast": "https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
                "&current=temperature_2m,apparent_temperature,relative_humidity_2m,pressure_msl,"
                "wind_speed_10m,wind_direction_10m,weather_code,is_day"
                "&hourly=temperature_2m"
                "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                "sunrise,sunset,uv_index_max&timezone=auto&forecast_days=7{units}",
    "wiki_search": "https://en.wikipedia.org/w/api.php?action=opensearch&search={q}&limit=3&namespace=0&format=json",
    "wiki_summary": "https://en.wikipedia.org/api/rest_v1/page/summary/{title}",
    "wiki_media": "https://en.wikipedia.org/api/rest_v1/page/media-list/{title}",
}
BBC = "https://feeds.bbci.co.uk/news/"
GUARD = "https://www.theguardian.com/"
SKY = "https://feeds.skynews.com/feeds/rss/"
NEWS_FEEDS = {
    "world": [BBC + "world/rss.xml", GUARD + "world/rss", SKY + "world.xml"],
    "top": [BBC + "rss.xml", BBC + "world/rss.xml", GUARD + "world/rss", SKY + "home.xml"],
    "africa": [BBC + "world/africa/rss.xml", GUARD + "world/africa/rss"],
    "technology": [BBC + "technology/rss.xml", GUARD + "uk/technology/rss", SKY + "technology.xml"],
    "business": [BBC + "business/rss.xml", GUARD + "uk/business/rss", SKY + "business.xml"],
    "science": [BBC + "science_and_environment/rss.xml", GUARD + "science/rss"],
    "sports": ["https://feeds.bbci.co.uk/sport/rss.xml", GUARD + "sport/rss", SKY + "sports.xml"],
    "entertainment": [BBC + "entertainment_and_arts/rss.xml", GUARD + "culture/rss"],
    "health": [BBC + "health/rss.xml", GUARD + "society/health/rss"],
}
SEARCH_FEEDS = ["top", "world", "africa", "technology", "business"]     # used for keyword news
VIDEO_FEEDS = [
    "https://www.youtube.com/feeds/videos.xml?channel_id=UC16niRr50-MSBwiO3YDb3RA",   # BBC News
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCNye-wNBqNL5ZzHSJj3l8Bg",   # Al Jazeera English
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCknLrEdhRCp1aegoMqRaCZg",   # DW News
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCoMdktPbSTixAyNGwb-UYkQ",   # Sky News
]
TOPIC_ALIASES = {
    "tech": "technology", "technology": "technology", "ai": "technology",
    "world": "world", "international": "world", "global": "world", "top": "top",
    "headlines": "top", "latest": "top", "general": "top", "today": "top",
    "africa": "africa", "business": "business", "economy": "business",
    "finance": "business", "markets": "business", "science": "science",
    "sport": "sports", "sports": "sports", "football": "sports", "soccer": "sports",
    "entertainment": "entertainment", "culture": "entertainment", "movies": "entertainment",
    "music": "entertainment", "health": "health",
}
CACHE_SECONDS = {"feed": 300, "forecast": 300, "geo": 3600, "wiki": 900}
WAIT_SECONDS = 7.0       # how long run() waits so Self can speak the result
HTTP_TIMEOUT = 6.0
MAX_BYTES = 2_500_000
ALIVE_SECONDS = 6.0

_lock = threading.Lock()
_server = None
_port = 0
_token = ""
_cmds: list[dict] = []
_last_poll = 0.0
_proc = None
_cache: dict = {}
_net = {"t": 0.0, "rx": 0, "tx": 0}
_procs = {"t": 0.0, "top": [], "count": 0}


# --------------------------------------------------------------------------
# Fetching helpers
# --------------------------------------------------------------------------
def _fetch(url: str, timeout: float = HTTP_TIMEOUT, limit: int = MAX_BYTES) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "JARVIS-Self-Panels/1.0 (personal assistant)",
        "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(limit)


def _cached(kind: str, key: str, make):
    ttl = CACHE_SECONDS.get(kind, 0)
    now = time.time()
    with _lock:
        hit = _cache.get((kind, key))
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = make()
    with _lock:
        _cache[(kind, key)] = (now, value)
    return value


def _json_get(url: str):
    return json.loads(_fetch(url).decode("utf-8", "replace"))


def _safe_url(u) -> str:
    u = str(u or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    return u if re.match(r"^https?://", u, re.I) else ""


# --------------------------------------------------------------------------
# WEATHER
# --------------------------------------------------------------------------
WMO = {0: "CLEAR", 1: "MOSTLY CLEAR", 2: "PARTLY CLOUDY", 3: "OVERCAST", 45: "FOG", 48: "FOG",
       51: "LIGHT DRIZZLE", 53: "DRIZZLE", 55: "HEAVY DRIZZLE", 56: "FREEZING DRIZZLE",
       57: "FREEZING DRIZZLE", 61: "LIGHT RAIN", 63: "RAIN", 65: "HEAVY RAIN",
       66: "FREEZING RAIN", 67: "FREEZING RAIN", 71: "LIGHT SNOW", 73: "SNOW", 75: "HEAVY SNOW",
       77: "SNOW GRAINS", 80: "SHOWERS", 81: "SHOWERS", 82: "HEAVY SHOWERS", 85: "SNOW SHOWERS",
       86: "SNOW SHOWERS", 95: "THUNDERSTORM", 96: "THUNDERSTORM", 99: "THUNDERSTORM"}
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW",
           "W", "WNW", "NW", "NNW"]


CAPITALS_RAW = (
    "afghanistan:Kabul,albania:Tirana,algeria:Algiers,andorra:Andorra la Vella,angola:Luanda,"
    "antigua and barbuda:Saint John's,argentina:Buenos Aires,armenia:Yerevan,australia:Canberra,"
    "austria:Vienna,azerbaijan:Baku,bahamas:Nassau,bahrain:Manama,bangladesh:Dhaka,barbados:Bridgetown,"
    "belarus:Minsk,belgium:Brussels,belize:Belmopan,benin:Porto-Novo,bhutan:Thimphu,bolivia:Sucre,"
    "bosnia and herzegovina:Sarajevo,botswana:Gaborone,brazil:Brasilia,brunei:Bandar Seri Begawan,"
    "bulgaria:Sofia,burkina faso:Ouagadougou,burundi:Gitega,cabo verde:Praia,cambodia:Phnom Penh,"
    "cameroon:Yaounde,canada:Ottawa,central african republic:Bangui,chad:N'Djamena,chile:Santiago,"
    "china:Beijing,colombia:Bogota,comoros:Moroni,congo:Brazzaville,democratic republic of the congo:Kinshasa,"
    "costa rica:San Jose,cote d'ivoire:Yamoussoukro,croatia:Zagreb,cuba:Havana,cyprus:Nicosia,czechia:Prague,"
    "denmark:Copenhagen,djibouti:Djibouti,dominica:Roseau,dominican republic:Santo Domingo,ecuador:Quito,"
    "egypt:Cairo,el salvador:San Salvador,equatorial guinea:Malabo,eritrea:Asmara,estonia:Tallinn,"
    "eswatini:Mbabane,ethiopia:Addis Ababa,fiji:Suva,finland:Helsinki,france:Paris,gabon:Libreville,"
    "gambia:Banjul,georgia:Tbilisi,germany:Berlin,ghana:Accra,greece:Athens,grenada:Saint George's,"
    "guatemala:Guatemala City,guinea:Conakry,guinea-bissau:Bissau,guyana:Georgetown,haiti:Port-au-Prince,"
    "honduras:Tegucigalpa,hungary:Budapest,iceland:Reykjavik,india:New Delhi,indonesia:Jakarta,iran:Tehran,"
    "iraq:Baghdad,ireland:Dublin,israel:Jerusalem,italy:Rome,jamaica:Kingston,japan:Tokyo,jordan:Amman,"
    "kazakhstan:Astana,kenya:Nairobi,kiribati:Tarawa,kosovo:Pristina,kuwait:Kuwait City,kyrgyzstan:Bishkek,"
    "laos:Vientiane,latvia:Riga,lebanon:Beirut,lesotho:Maseru,liberia:Monrovia,libya:Tripoli,"
    "liechtenstein:Vaduz,lithuania:Vilnius,luxembourg:Luxembourg,madagascar:Antananarivo,malawi:Lilongwe,"
    "malaysia:Kuala Lumpur,maldives:Male,mali:Bamako,malta:Valletta,marshall islands:Majuro,"
    "mauritania:Nouakchott,mauritius:Port Louis,mexico:Mexico City,micronesia:Palikir,moldova:Chisinau,"
    "monaco:Monaco,mongolia:Ulaanbaatar,montenegro:Podgorica,morocco:Rabat,mozambique:Maputo,"
    "myanmar:Naypyidaw,namibia:Windhoek,nauru:Yaren,nepal:Kathmandu,netherlands:Amsterdam,"
    "new zealand:Wellington,nicaragua:Managua,niger:Niamey,nigeria:Abuja,north korea:Pyongyang,"
    "north macedonia:Skopje,norway:Oslo,oman:Muscat,pakistan:Islamabad,palau:Ngerulmud,palestine:Ramallah,"
    "panama:Panama City,papua new guinea:Port Moresby,paraguay:Asuncion,peru:Lima,philippines:Manila,"
    "poland:Warsaw,portugal:Lisbon,qatar:Doha,romania:Bucharest,russia:Moscow,rwanda:Kigali,"
    "saint kitts and nevis:Basseterre,saint lucia:Castries,saint vincent and the grenadines:Kingstown,"
    "samoa:Apia,san marino:San Marino,sao tome and principe:Sao Tome,saudi arabia:Riyadh,senegal:Dakar,"
    "serbia:Belgrade,seychelles:Victoria,sierra leone:Freetown,singapore:Singapore,slovakia:Bratislava,"
    "slovenia:Ljubljana,solomon islands:Honiara,somalia:Mogadishu,south africa:Pretoria,south korea:Seoul,"
    "south sudan:Juba,spain:Madrid,sri lanka:Colombo,sudan:Khartoum,suriname:Paramaribo,sweden:Stockholm,"
    "switzerland:Bern,syria:Damascus,taiwan:Taipei,tajikistan:Dushanbe,tanzania:Dodoma,thailand:Bangkok,"
    "timor-leste:Dili,togo:Lome,tonga:Nuku'alofa,trinidad and tobago:Port of Spain,tunisia:Tunis,"
    "turkey:Ankara,turkmenistan:Ashgabat,tuvalu:Funafuti,uganda:Kampala,ukraine:Kyiv,"
    "united arab emirates:Abu Dhabi,united kingdom:London,united states:Washington,uruguay:Montevideo,"
    "uzbekistan:Tashkent,vanuatu:Port Vila,vatican city:Vatican City,venezuela:Caracas,vietnam:Hanoi,"
    "yemen:Sanaa,zambia:Lusaka,zimbabwe:Harare"
)
CAPITALS = dict(p.split(":", 1) for p in CAPITALS_RAW.split(","))
COUNTRY_ALIASES = {
    "usa": "united states", "us": "united states", "u s": "united states", "united states of america": "united states",
    "america": "united states", "uk": "united kingdom", "britain": "united kingdom", "great britain": "united kingdom",
    "england": "united kingdom", "scotland": "united kingdom", "wales": "united kingdom",
    "ivory coast": "cote d'ivoire", "czech republic": "czechia", "turkiye": "turkey", "burma": "myanmar",
    "drc": "democratic republic of the congo", "dr congo": "democratic republic of the congo",
    "democratic republic of congo": "democratic republic of the congo", "republic of the congo": "congo",
    "cape verde": "cabo verde", "swaziland": "eswatini", "east timor": "timor-leste", "uae": "united arab emirates",
    "korea": "south korea", "republic of korea": "south korea", "holland": "netherlands", "macedonia": "north macedonia",
    "vatican": "vatican city", "palestinian territories": "palestine", "state of palestine": "palestine",
    "russian federation": "russia", "the gambia": "gambia", "the bahamas": "bahamas", "laos pdr": "laos",
    "federated states of micronesia": "micronesia", "bosnia": "bosnia and herzegovina",
}


def _canon(name: str) -> str:
    """Lower-case, accent-free, 'the'-free version of a place name, with common aliases applied."""
    import unicodedata
    t = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    t = " ".join(re.sub(r"[^a-z' -]+", " ", t).split())
    if t.startswith("the "):
        t = t[4:]
    return COUNTRY_ALIASES.get(t, t)


def _country_place(q: str):
    """If q is a country name, return its capital as the place to look up."""
    canon = _canon(q)
    cap = CAPITALS.get(canon)
    if not cap:
        return None
    hit = _geocode(cap, canon)
    if not hit:
        return None
    return {"title": canon.upper(), "sub": hit["sub"], "lat": hit["lat"], "lng": hit["lng"]}


def _geocode(q: str, country: str = ""):
    """Look a place up. With `country` (a canonical country name) pick the match inside it."""
    def make():
        n = 10 if country else 1
        data = _json_get(UP["geocode"].format(q=urllib.parse.quote(q), n=n))
        res = data.get("results") or []
        if not res:
            return None
        r = next((x for x in res if country and _canon(x.get("country")) == country), res[0])
        sub = ", ".join(dict.fromkeys(x for x in (r.get("name"), r.get("admin1"), r.get("country")) if x))
        return {"title": str(r.get("name") or q).upper(), "sub": sub,
                "lat": float(r["latitude"]), "lng": float(r["longitude"])}
    return _cached("geo", f"g:{q.lower()}|{country}", make)


def _weather_job(place: str, fahrenheit: bool = False):
    spot = _country_place(place) or _geocode(place)
    if not spot:
        raise LookupError(f"I couldn't find a place called {place}.")
    units = "&temperature_unit=fahrenheit&wind_speed_unit=mph" if fahrenheit else ""
    key = f"{round(spot['lat'], 2)},{round(spot['lng'], 2)},{int(fahrenheit)}"
    d = _cached("forecast", key, lambda: _json_get(
        UP["forecast"].format(lat=spot["lat"], lon=spot["lng"], units=units)))
    cur, hourly, daily = d["current"], d["hourly"], d["daily"]
    now_local = str(cur.get("time", ""))
    times = hourly.get("time") or []
    start = next((i for i, t in enumerate(times) if t >= now_local[:13] + ":00"), 0)
    hours = [{"t": t[11:16], "v": v} for t, v in
             zip(times[start:start + 24], (hourly.get("temperature_2m") or [])[start:start + 24])
             if v is not None]
    days = []
    for i, day in enumerate(daily.get("time") or []):
        try:
            label = "TODAY" if i == 0 else datetime.strptime(day, "%Y-%m-%d").strftime("%a").upper()
        except ValueError:
            label = day
        days.append({"day": label, "code": daily["weather_code"][i],
                     "rain": daily["precipitation_probability_max"][i],
                     "min": daily["temperature_2m_min"][i], "max": daily["temperature_2m_max"][i]})
    deg = cur.get("wind_direction_10m")
    compass = COMPASS[int((float(deg) / 22.5) + 0.5) % 16] if deg is not None else ""
    code = int(cur.get("weather_code") or 0)
    payload = {
        "title": spot["title"], "sub": spot["sub"], "local": now_local,
        "temp": cur.get("temperature_2m"), "feels": cur.get("apparent_temperature"),
        "code": code, "is_day": int(cur.get("is_day", 1)), "desc": WMO.get(code, "—"),
        "humidity": cur.get("relative_humidity_2m"), "wind": cur.get("wind_speed_10m"),
        "wind_dir": compass, "pressure": cur.get("pressure_msl"),
        "uv": (daily.get("uv_index_max") or [None])[0],
        "sunrise": ((daily.get("sunrise") or [""])[0] or "")[11:16],
        "sunset": ((daily.get("sunset") or [""])[0] or "")[11:16],
        "hourly": hours, "daily": days,
        "unit": "F" if fahrenheit else "C", "wind_unit": "mph" if fahrenheit else "km/h",
    }
    today = days[0] if days else {}
    word = "Fahrenheit" if fahrenheit else "Celsius"
    spoken = (f"{spot['sub']}: {payload['desc'].lower()}, {payload['temp']:.0f} degrees {word}, "
              f"feels like {payload['feels']:.0f}. Humidity {payload['humidity']:.0f} percent, "
              f"wind {payload['wind']:.0f} {payload['wind_unit']} {compass}.")
    if today:
        spoken += (f" Today's high is {today['max']:.0f} and the low is {today['min']:.0f}, "
                   f"with a {today['rain'] or 0:.0f} percent chance of rain.")
    return payload, spoken


# --------------------------------------------------------------------------
# SYSTEM
# --------------------------------------------------------------------------
def _gpu():
    try:
        import pynvml                                  # shipped by the nvidia-ml-py package
        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        name = pynvml.nvmlDeviceGetName(h)
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        return {"percent": int(util.gpu), "name": str(name)}
    except Exception:
        return None


def _problems(p: dict) -> list[str]:
    out = []
    d = p["disk"]
    if d["percent"] >= 90:
        out.append(f"Disk {d['drive']} is {d['percent']:.0f}% full - only {d['free_gb']:.1f} GB free. This is critically low.")
    elif d["percent"] >= 80:
        out.append(f"Disk {d['drive']} is {d['percent']:.0f}% full ({d['free_gb']:.1f} GB free).")
    if p["ram"]["percent"] >= 85:
        out.append(f"Memory is {p['ram']['percent']:.0f}% used - close heavy apps or browser tabs.")
    if p["cpu"] >= 85:
        out.append(f"CPU is working hard ({p['cpu']:.0f}%).")
    if p.get("gpu") and p["gpu"]["percent"] >= 90:
        out.append(f"GPU is at {p['gpu']['percent']}%.")
    b = p.get("battery")
    if b and not b["plugged"] and b["percent"] < 20:
        out.append(f"Battery is low ({b['percent']:.0f}%) - plug in the charger.")
    if p["uptime_s"] > 7 * 86400:
        out.append("The PC hasn't been restarted in over a week; a restart can fix slowness.")
    if p["top"] and p["top"][0]["mb"] > 2000:
        out.append(f"{p['top'][0]['name']} is using {p['top'][0]['mb'] / 1024:.1f} GB of memory.")
    return out


def _system_payload(measure: bool = False) -> dict:
    import psutil
    if measure:
        psutil.cpu_percent(None, percpu=True)
        cpu = psutil.cpu_percent(interval=0.7)
        cores = psutil.cpu_percent(None, percpu=True)
    else:
        cpu = psutil.cpu_percent(None)
        cores = psutil.cpu_percent(None, percpu=True)
    vm = psutil.virtual_memory()
    root = (os.environ.get("SystemDrive", "C:") + "\\") if os.name == "nt" else "/"
    du = psutil.disk_usage(root)
    now = time.time()
    io = psutil.net_io_counters()
    down = up = 0.0
    with _lock:
        if _net["t"] and now - _net["t"] > 0.2:
            dt = now - _net["t"]
            down = max(0.0, (io.bytes_recv - _net["rx"]) * 8 / dt / 1e6)
            up = max(0.0, (io.bytes_sent - _net["tx"]) * 8 / dt / 1e6)
        _net.update(t=now, rx=io.bytes_recv, tx=io.bytes_sent)
        stale = now - _procs["t"] > 3
    if stale:
        agg: dict = {}
        for pr in psutil.process_iter(["name", "memory_info"]):
            try:
                mi = pr.info["memory_info"]
                nm = pr.info["name"] or "?"
                agg[nm] = agg.get(nm, 0) + (mi.rss if mi else 0)
            except Exception:
                continue
        top = [{"name": n, "mb": round(v / 1048576)} for n, v in
               sorted(agg.items(), key=lambda kv: -kv[1])[:5]]
        with _lock:
            _procs.update(t=now, top=top, count=len(psutil.pids()))
    with _lock:
        top, count = list(_procs["top"]), _procs["count"]
    batt = None
    try:
        b = psutil.sensors_battery()
        if b is not None:
            batt = {"percent": b.percent, "plugged": bool(b.power_plugged)}
    except Exception:
        pass
    freq = None
    try:
        f = psutil.cpu_freq()
        freq = round(f.current / 1000, 2) if f and f.current else None
    except Exception:
        pass
    p = {
        "host": platform.node(), "os": f"{platform.system()} {platform.release()}",
        "uptime_s": int(now - psutil.boot_time()),
        "cpu": round(cpu, 1), "cores": [round(c) for c in cores], "ghz": freq,
        "ram": {"percent": vm.percent, "used_gb": round(vm.used / 1024 ** 3, 1),
                "total_gb": round(vm.total / 1024 ** 3, 1)},
        "disk": {"drive": root.rstrip("\\/") or "/", "percent": du.percent,
                 "free_gb": round(du.free / 1024 ** 3, 1), "total_gb": round(du.total / 1024 ** 3, 1)},
        "gpu": _gpu(), "net": {"down": round(down, 2), "up": round(up, 2)},
        "procs": count, "top": top, "battery": batt,
    }
    p["problems"] = _problems(p)
    return p


def _system_job():
    p = _system_payload(measure=True)
    gpu = f" GPU {p['gpu']['percent']} percent." if p["gpu"] else ""
    spoken = (f"CPU is at {p['cpu']:.0f} percent. Memory is {p['ram']['percent']:.0f} percent, "
              f"{p['ram']['used_gb']} of {p['ram']['total_gb']} gigabytes. Disk {p['disk']['drive']} is "
              f"{p['disk']['percent']:.0f} percent full with {p['disk']['free_gb']} gigabytes free.{gpu}")
    if p["problems"]:
        spoken += " Problems found: " + " ".join(p["problems"][:3])
    else:
        spoken += " Everything is running well."
    return {"snapshot": p}, spoken


# --------------------------------------------------------------------------
# NEWS (headlines + pictures + videos)
# --------------------------------------------------------------------------
NS_MEDIA = "{http://search.yahoo.com/mrss/}"
NS_ATOM = "{http://www.w3.org/2005/Atom}"
NS_YT = "{http://www.youtube.com/xml/schemas/2015}"
STOP = set("this that with from have will about their after over into your what when they been were more than "
           "says said news live update latest watch video amid just still could would year years back".split())


def _clean(text: str, limit: int = 240) -> str:
    text = re.sub(r"</?(?:br|p|div|li|ul|ol|h\d)\b[^>]*>", " ", str(text or ""), flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)          # inline tags (b, i, a...) vanish without leaving gaps
    text = " ".join(htmllib.unescape(text).split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "..."


def _item_image(it, desc_html: str):
    best, best_w = "", -1
    for tag in ("thumbnail", "content"):
        for el in it.iter(NS_MEDIA + tag):
            url = _safe_url(el.get("url"))
            if not url:
                continue
            if tag == "content" and not (el.get("medium") == "image"
                                         or str(el.get("type") or "").startswith("image")
                                         or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)):
                continue
            try:
                w = int(el.get("width") or 0)
            except ValueError:
                w = 0
            if w > best_w:
                best, best_w = url, w
    if not best:
        for el in it.iter("enclosure"):
            if str(el.get("type") or "").startswith("image") and _safe_url(el.get("url")):
                best = _safe_url(el.get("url"))
                break
    if not best:
        m = re.search(r"<img[^>]+src=[\"']([^\"']+)", desc_html or "", re.I)
        best = _safe_url(m.group(1)) if m else ""
    return best


def _bigger(url: str) -> str:
    """BBC thumbnails are 240 px wide; the same picture exists larger."""
    return re.sub(r"/(standard|news)/\d{2,4}/", r"/\1/800/", url) if "ichef.bbci.co.uk" in url else url


def _parse_news(data: bytes, source: str) -> list[dict]:
    root = ET.fromstring(data)
    out = []
    for it in root.iter("item"):
        title = _clean(it.findtext("title"), 200)
        link = _safe_url(it.findtext("link"))
        if not title or not link:
            continue
        desc = it.findtext("description") or ""
        try:
            ts = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()
        except Exception:
            ts = 0.0
        img = _item_image(it, desc)
        out.append({"title": title, "link": link, "summary": _clean(desc), "source": source,
                    "ts": ts, "image": _bigger(img) if img else "", "thumb": img})
    return out


def _source_name(url: str) -> str:
    return ("BBC" if "bbci" in url else "The Guardian" if "guardian" in url
            else "Sky News" if "sky" in url else "News")


def _feed_items(url: str) -> list[dict]:
    return _cached("feed", url, lambda: _parse_news(_fetch(url), _source_name(url)))


def _parse_videos(data: bytes) -> list[dict]:
    root = ET.fromstring(data)
    channel = (root.findtext(NS_ATOM + "author/" + NS_ATOM + "name") or "").strip()
    out = []
    for e in root.iter(NS_ATOM + "entry"):
        vid = (e.findtext(NS_YT + "videoId") or "").strip()
        title = _clean(e.findtext(NS_ATOM + "title"), 160)
        if not re.fullmatch(r"[\w-]{11}", vid) or not title:
            continue
        pub = e.findtext(NS_ATOM + "published") or ""
        try:
            ts = datetime.fromisoformat(pub.replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts = 0.0
        out.append({"id": vid, "title": title, "channel": channel, "ts": ts,
                    "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"})
    return out


def _video_items(url: str) -> list[dict]:
    return _cached("feed", url, lambda: _parse_videos(_fetch(url)))


def _gather(fn, urls: list[str]) -> list:
    items: list = []
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        for fut in [pool.submit(fn, u) for u in urls]:
            try:
                items.extend(fut.result(timeout=HTTP_TIMEOUT + 2))
            except Exception:
                continue
    return items


def _tokens(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]{4,}", text.lower()) if w not in STOP}


def _news_job(topic: str):
    raw = (topic or "").strip().lower()
    cat = TOPIC_ALIASES.get(raw)
    keyword = ""
    if cat:
        urls = NEWS_FEEDS[cat]
        heading = cat.upper() if cat != "top" else "TOP STORIES"
    elif raw:
        urls = list(dict.fromkeys(u for c in SEARCH_FEEDS for u in NEWS_FEEDS[c]))
        keyword, heading = raw, raw.upper()
    else:
        urls, heading = NEWS_FEEDS["top"], "TOP STORIES"

    with cf.ThreadPoolExecutor(max_workers=2) as pool:
        news_f = pool.submit(_gather, _feed_items, urls)
        vid_f = pool.submit(_gather, _video_items, VIDEO_FEEDS)
        items = news_f.result()
        try:
            videos = vid_f.result(timeout=HTTP_TIMEOUT + 3)
        except Exception:
            videos = []
    items = [dict(i) for i in items]            # work on copies: the originals live in the cache
    videos = [dict(v) for v in videos]

    if keyword:
        words = [w for w in re.findall(r"[a-z0-9]+", keyword) if len(w) > 2] or [keyword]
        items = [i for i in items if all(w in (i["title"] + " " + i["summary"]).lower() for w in words)]
    seen, uniq = set(), []
    for i in sorted(items, key=lambda x: -x["ts"]):
        k = re.sub(r"[^a-z0-9]+", " ", i["title"].lower()).strip()
        if k and k not in seen:
            seen.add(k)
            uniq.append(i)
    # prefer stories that have a picture, but keep the newest order otherwise
    with_img = [i for i in uniq if i["image"]]
    without = [i for i in uniq if not i["image"]]
    stories = (with_img + without)[:10]
    if not stories:
        raise LookupError(f"I couldn't find fresh headlines about {topic or 'the news'}.")

    videos = sorted({v["id"]: v for v in videos}.values(), key=lambda v: -v["ts"])
    for s in stories:
        st = _tokens(s["title"] + " " + s["summary"])
        best, score = None, 1
        for v in videos:
            n = len(st & _tokens(v["title"]))
            if n > score:
                best, score = v, n
        s["video"] = best["id"] if best else ""
        s.pop("ts", None)
    for v in videos:
        v.pop("ts", None)
    spoken = f"{heading.title()}. " + " ".join(
        f"{n}. {s['title']} ({s['source']})." for n, s in enumerate(stories[:5], 1))
    spoken += " The pictures and videos are on screen."
    return {"heading": heading, "stories": stories, "videos": videos[:8],
            "keyword": bool(keyword), "topic": cat or raw or "top"}, spoken


# --------------------------------------------------------------------------
# INFO / SEARCH (Wikipedia text + pictures)
# --------------------------------------------------------------------------
def _info_job(query: str):
    q = (query or "").strip()
    if not q:
        raise LookupError("What should I look up?")
    res = _cached("wiki", "s:" + q.lower(), lambda: _json_get(UP["wiki_search"].format(q=urllib.parse.quote(q))))
    titles = res[1] if isinstance(res, list) and len(res) > 1 else []
    summary = None
    for t in titles:
        s = _cached("wiki", "m:" + t, lambda t=t: _json_get(
            UP["wiki_summary"].format(title=urllib.parse.quote(t.replace(" ", "_"), safe=""))))
        if s.get("type") != "disambiguation" and s.get("extract"):
            summary = s
            break
    if not summary:
        raise LookupError(f"I couldn't find anything about {q}.")
    title = summary.get("title") or q
    images = []
    hero = _safe_url((summary.get("originalimage") or {}).get("source")) or \
        _safe_url((summary.get("thumbnail") or {}).get("source"))
    if hero:
        images.append({"src": hero, "caption": title})
    try:
        media = _cached("wiki", "ml:" + title, lambda: _json_get(
            UP["wiki_media"].format(title=urllib.parse.quote(title.replace(" ", "_"), safe=""))))
        for it in media.get("items") or []:
            if it.get("type") != "image" or len(images) >= 9:
                continue
            sets = it.get("srcset") or []
            src = _safe_url(sets[-1].get("src")) if sets else ""
            if not src or re.search(r"\.svg|logo|icon|flag_of|commons-logo", src, re.I):
                continue
            if any(src.split("/")[-1] == i["src"].split("/")[-1] for i in images):
                continue
            cap = _clean(((it.get("caption") or {}).get("text")) or it.get("title") or "", 120)
            images.append({"src": src, "caption": cap})
    except Exception:
        pass
    page = _safe_url(((summary.get("content_urls") or {}).get("desktop") or {}).get("page"))
    extract = _clean(summary.get("extract"), 900)
    payload = {"title": title, "desc": _clean(summary.get("description"), 120), "extract": extract,
               "images": images, "page": page,
               "videos": "https://www.youtube.com/results?search_query=" + urllib.parse.quote(title)}
    sentences = re.split(r"(?<=[.!?])\s+", extract)
    spoken = f"{title}. " + " ".join(sentences[:2])[:420]
    spoken += " Pictures are on screen." if images else ""
    return payload, spoken


# --------------------------------------------------------------------------
# DISK: what is using the space, what is safe to clean, and how the drive is
# split into partitions. READ-ONLY: this never deletes or changes anything.
# --------------------------------------------------------------------------
SCAN_TIMEOUT = 240.0               # give up (and show partial results) after this many seconds
BIG_MIN = 100 * 1024 * 1024        # files at least this big go in "biggest files"
KEEP_MIN = 20 * 1024 * 1024        # folders/files smaller than this are only counted, not listed
KEEP_DEPTH = 4                     # how deep you can click into the folder list
CLEAN_MIN = 50 * 1024 * 1024
GAP_MIN = 100 * 1024 * 1024        # unallocated gaps smaller than this are ignored
_disk_lock = threading.Lock()
_disk: dict = {"state": "idle"}
_tree: dict = {}

GPT_KINDS = {"c12a7328-f81f-11d2-ba4b-00a0c93ec93b": ("EFI", "sys"),
             "e3c9e316-0b5c-4db8-817d-f92df00215ae": ("RESERVED", "sys"),
             "de94bba4-06d1-4d40-a16a-bfd50179d6ac": ("RECOVERY", "recovery"),
             "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": ("DATA", "data")}


def _fmt(n: float) -> str:
    n = float(n or 0)
    if n >= 1 << 30:
        return f"{n / (1 << 30):.{0 if n >= 10 * (1 << 30) else 1}f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{n / 1024:.0f} KB"


def _disk_root(drive: str) -> str:
    """Turn 'c', 'C:' or '' into a drive root such as 'C:\\'."""
    if os.name != "nt":
        return "/"
    d = (drive or "").strip().rstrip("\\/:").upper() or os.environ.get("SystemDrive", "C:").rstrip(":").upper()
    if not re.fullmatch(r"[A-Z]", d):
        raise ValueError("That doesn't look like a drive letter.")
    root = d + ":\\"
    if not os.path.exists(root):
        raise LookupError(f"I can't find a drive {d}:.")
    return root


def _is_reparse_dir(e) -> bool:
    """Junctions and symlinks point elsewhere and can loop forever - skip them."""
    try:
        if e.is_symlink():
            return True
        if getattr(e, "is_junction", None) and e.is_junction():
            return True
        return bool(e.stat(follow_symlinks=False).st_file_attributes & 0x400)
    except (AttributeError, OSError):
        return False


def _quick_size(path: str, seconds: float = 20.0) -> int:
    """Size of a file or folder (used for the 'safe to clean' spots)."""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        if not os.path.isdir(path):
            return 0
    except OSError:
        return 0
    total, stop = 0, time.time() + seconds
    stack = [path]
    while stack and time.time() < stop:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not _is_reparse_dir(e):
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _clean_candidates() -> list[dict]:
    env = os.environ
    local, user = env.get("LOCALAPPDATA", ""), env.get("USERPROFILE", "")
    win = env.get("SystemRoot", r"C:\Windows")
    drive = env.get("SystemDrive", "C:")
    j = os.path.join
    spec = [
        ("Temporary files (your account)", env.get("TEMP", ""), "safe",
         "Settings > System > Storage > Temporary files, then tick the safe items and Remove."),
        ("Windows temp folder", j(win, "Temp"), "safe", "Disk Cleanup (press Win+R, type cleanmgr) > Temporary files."),
        ("Windows Update download cache", j(win, "SoftwareDistribution", "Download"), "safe",
         "Disk Cleanup > Clean up system files > Windows Update Cleanup."),
        ("Previous Windows installation", drive + "\\Windows.old", "safe",
         "Disk Cleanup > Clean up system files > Previous Windows installation(s). You cannot roll back afterwards."),
        ("Chrome cache", j(local, "Google", "Chrome", "User Data", "Default", "Cache"), "safe",
         "Chrome > Settings > Privacy > Delete browsing data > Cached images and files."),
        ("Edge cache", j(local, "Microsoft", "Edge", "User Data", "Default", "Cache"), "safe",
         "Edge > Settings > Privacy > Delete browsing data > Cached images and files."),
        ("Downloads folder", j(user, "Downloads"), "review",
         "Open it, sort by size, and delete or move to another drive what you no longer need."),
        ("Desktop", j(user, "Desktop"), "review",
         "Old installers (.zip/.exe) on the desktop are usually safe to remove after installing."),
        ("Hibernation file (hiberfil.sys)", drive + "\\hiberfil.sys", "info",
         "Windows needs it for hibernate and Fast Startup. If you never use those it can be shrunk - ask me how."),
    ]
    out = []
    for label, path, kind, how in spec:
        if not path:
            continue
        size = _quick_size(path)
        if size >= CLEAN_MIN:
            out.append({"label": label, "path": path, "size": size, "kind": kind, "how": how})
    return sorted(out, key=lambda c: -c["size"])


# ---- partitions ------------------------------------------------------------
def _ps_json(command: str):
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        data = json.loads(out) if out.strip() else None
    except Exception:
        return None
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else None


def _letter(v) -> str:
    if isinstance(v, int) and v > 0:
        return chr(v)
    return v.strip().upper() if isinstance(v, str) and len(v.strip()) == 1 else ""


def _volumes() -> list[dict]:
    import psutil
    out = []
    for p in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        out.append({"letter": p.mountpoint.rstrip("\\/:"), "total": u.total, "free": u.free,
                    "percent": u.percent, "fstype": p.fstype})
    return out


def _build_layout(parts: list, disks: list, drive: str, volumes: list):
    """Returns (layout of the disk that holds `drive`, advice sentences)."""
    drive = drive.rstrip(":\\/").upper()
    free_by = {v["letter"].upper(): v for v in volumes}
    by_disk: dict = {}
    for p in parts:
        try:
            by_disk.setdefault(int(p["DiskNumber"]), []).append(p)
        except (KeyError, TypeError, ValueError):
            continue
    layouts = {}
    for dn, plist in by_disk.items():
        plist.sort(key=lambda p: int(p.get("Offset") or 0))
        end, segs = 0, []
        disk_size = next((int(d.get("Size") or 0) for d in disks if str(d.get("Number")) == str(dn)), 0)
        for p in plist:
            off, size = int(p.get("Offset") or 0), int(p.get("Size") or 0)
            if off - end >= GAP_MIN:
                segs.append({"label": "UNALLOCATED", "kind": "free", "size": off - end, "target": False})
            letter = _letter(p.get("DriveLetter"))
            guid = str(p.get("GptType") or "").strip("{}").lower()
            name, kind = GPT_KINDS.get(guid, ("", "data"))
            if letter:
                name, kind = letter + ":", "data"
            elif not name:
                name = f"PARTITION {p.get('PartitionNumber', '?')}"
            segs.append({"label": name, "kind": kind, "size": size, "target": letter == drive,
                         "free": free_by.get(letter, {}).get("free") if letter else None})
            end = off + size
        if disk_size and disk_size - end >= GAP_MIN:
            segs.append({"label": "UNALLOCATED", "kind": "free", "size": disk_size - end, "target": False})
        layouts[dn] = segs
    mine = next(((dn, s) for dn, s in layouts.items() if any(x["target"] for x in s)), None)
    if mine is None:
        return None, []
    dn, segs = mine
    idx = next(i for i, x in enumerate(segs) if x["target"])
    j = idx + 1
    gap = segs[j]["size"] if j < len(segs) and segs[j]["kind"] == "free" else 0
    if gap:
        j += 1                                    # look past a small gap at the next real partition
    nxt = segs[j] if j < len(segs) else None
    advice = []
    if gap >= 1 << 30:
        advice.append(f"Good news: there is {_fmt(gap)} of unallocated space right after {drive}:. "
                      f"In Disk Management (right-click Start > Disk Management), right-click {drive}: and choose Extend Volume.")
    elif nxt is None:
        advice.append(f"{drive}: is the last partition on its disk, with no free space after it. To grow it you "
                      f"would have to free space by shrinking another partition on this disk, which needs a partition tool.")
    elif nxt["kind"] == "recovery":
        advice.append(f"A recovery partition ({_fmt(nxt['size'])}) sits right after {drive}:, so Windows' built-in tool "
                      f"cannot extend {drive}: with space from another partition. Moving a recovery partition is risky - "
                      f"I would not do that unless you have a full backup.")
    elif nxt["kind"] == "data":
        extra = f" It has {_fmt(nxt['free'])} free." if nxt.get("free") else ""
        advice.append(f"{nxt['label']} sits right after {drive}:.{extra} Windows can only grow {drive}: into UNALLOCATED "
                      f"space directly after it. Giving {drive}: part of {nxt['label']} means backing up, shrinking "
                      f"{nxt['label']} from its left side and moving it, which needs a partition tool and carries a risk of data loss.")
    else:
        advice.append(f"The partition after {drive}: is a system partition, so {drive}: cannot simply be extended.")
    others = [v for k, v in free_by.items() if k != drive and v["free"] >= 20 * (1 << 30)]
    if others:
        best = max(others, key=lambda v: v["free"])
        advice.append(f"The safest way to get space back is to move big files to {best['letter']}: "
                      f"({_fmt(best['free'])} free). No partition changes, no risk to Windows.")
    advice.append("Always back up first. Do not resize partitions while the PC is low on battery or when BitLocker "
                  "is on without your recovery key.")
    return {"disk": dn, "segments": segs}, advice


def _partition_info(drive: str, volumes: list):
    parts = _ps_json("Get-Partition | Select-Object DiskNumber,PartitionNumber,DriveLetter,Offset,Size,GptType | ConvertTo-Json -Compress")
    disks = _ps_json("Get-Disk | Select-Object Number,Size | ConvertTo-Json -Compress")
    if not parts:
        return None, ["I couldn't read the hidden partitions (Windows may need administrator rights for that), "
                      "so I can only show your drive letters."]
    return _build_layout(parts, disks or [], drive, volumes)


# ---- the scan ----------------------------------------------------------------
def _scan_drive(root: str, drive_label: str = "") -> None:
    started = time.time()
    deadline = started + SCAN_TIMEOUT
    cnt = [0, 0]                                  # files, bytes (approximate while running)
    partial = [False]
    big: list = []
    big_lock = threading.Lock()
    tree: dict = {}

    def note_big(size: int, path: str):
        with big_lock:
            big.append((size, path))
            if len(big) > 40:
                big.sort(reverse=True)
                del big[15:]

    def walk(path: str, depth: int) -> int:
        total, kids = 0, []
        try:
            it = os.scandir(path)
        except OSError:
            return 0
        with it:
            for e in it:
                if time.time() > deadline:
                    partial[0] = True
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if _is_reparse_dir(e) or depth > 60:
                            continue
                        sz = walk(e.path, depth + 1)
                        total += sz
                        if sz >= KEEP_MIN:
                            kids.append((e.name, sz, True))
                    elif e.is_file(follow_symlinks=False):
                        sz = e.stat(follow_symlinks=False).st_size
                        total += sz
                        cnt[0] += 1
                        cnt[1] += sz
                        if sz >= BIG_MIN:
                            note_big(sz, e.path)
                        if sz >= KEEP_MIN:
                            kids.append((e.name, sz, False))
                except OSError:
                    continue
        if depth <= KEEP_DEPTH and total >= KEEP_MIN:
            kids.sort(key=lambda k: -k[1])
            tree[path] = {"size": total, "kids": kids[:15]}
        return total

    top_totals: dict = {}
    top_kids: dict = {}
    root_files: list = []
    jobs = []
    try:
        with os.scandir(root) as it:
            tops = list(it)
    except OSError as e:
        with _disk_lock:
            _disk.update(state="error", error=f"I couldn't open {root} ({type(e).__name__}).")
        return
    for t in tops:
        try:
            if t.is_dir(follow_symlinks=False) and not _is_reparse_dir(t):
                top_totals[t.path] = 0
                top_kids[t.path] = []
                try:
                    with os.scandir(t.path) as it2:
                        subs = list(it2)
                except OSError:
                    continue
                for s in subs:
                    try:
                        if s.is_dir(follow_symlinks=False):
                            if not _is_reparse_dir(s):
                                jobs.append((t.path, s.name, s.path))
                        elif s.is_file(follow_symlinks=False):
                            sz = s.stat(follow_symlinks=False).st_size
                            top_totals[t.path] += sz
                            cnt[0] += 1
                            cnt[1] += sz
                            if sz >= BIG_MIN:
                                note_big(sz, s.path)
                            if sz >= KEEP_MIN:
                                top_kids[t.path].append((s.name, sz, False))
                    except OSError:
                        continue
            elif t.is_file(follow_symlinks=False):
                sz = t.stat(follow_symlinks=False).st_size
                root_files.append((t.name, sz, False))
                cnt[0] += 1
                cnt[1] += sz
                if sz >= BIG_MIN:
                    note_big(sz, t.path)
        except OSError:
            continue

    def snapshot_tops():
        rows = [(os.path.basename(p) or p, sz, True, p) for p, sz in top_totals.items()]
        rows += [(n, sz, False, os.path.join(root, n)) for n, sz, _ in root_files if sz >= KEEP_MIN]
        rows.sort(key=lambda r: -r[1])
        return [{"name": n, "size": sz, "dir": d, "path": p} for n, sz, d, p in rows[:12]]

    def publish(state: str):
        with _disk_lock:
            _disk.update(state=state, files=cnt[0], bytes=cnt[1], tops=snapshot_tops(),
                         elapsed=time.time() - started, partial=partial[0])

    publish("scanning")
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(walk, path, 2): (top, name, path) for top, name, path in jobs}
        for n, fut in enumerate(cf.as_completed(futs), 1):
            top, name, path = futs[fut]
            try:
                sz = fut.result()
            except Exception:
                sz = 0
            top_totals[top] += sz
            if sz >= KEEP_MIN:
                top_kids[top].append((name, sz, True))
            if n % 5 == 0:
                publish("scanning")

    for top, total in top_totals.items():
        if total >= KEEP_MIN:
            kids = sorted(top_kids[top], key=lambda k: -k[1])[:15]
            tree[top] = {"size": total, "kids": kids}
    tree[root] = {"size": sum(top_totals.values()) + sum(sz for _, sz, _ in root_files),
                  "kids": [(r["name"], r["size"], r["dir"]) for r in snapshot_tops()]}
    with big_lock:
        biggest = sorted(big, reverse=True)[:12]
    with _disk_lock:
        _tree.clear()
        _tree.update(tree)
        _disk["big"] = [{"name": os.path.basename(p), "path": p, "size": s} for s, p in biggest]
    publish("finishing")

    letter = (drive_label or root).rstrip("\\/:").upper()
    vols = _volumes()
    try:
        layout, advice = _partition_info(letter, vols)
    except Exception:
        layout, advice = None, []
    try:
        clean = _clean_candidates() if os.name == "nt" else []
    except Exception:
        clean = []
    with _disk_lock:
        _disk.update(layout=layout, advice=advice, clean=clean, volumes=vols)
    publish("done")


def _disk_snapshot() -> dict:
    with _disk_lock:
        d = dict(_disk)
    if d.get("state") in (None, "idle"):
        return {"state": "idle"}
    import psutil
    try:
        u = psutil.disk_usage(d.get("root", "/"))
        d["usage"] = {"percent": u.percent, "free": u.free, "total": u.total, "used": u.used}
    except Exception:
        d["usage"] = None
    d.pop("root", None)
    return d


def _disk_children(path: str) -> list[dict]:
    with _disk_lock:
        rec = _tree.get(path)
    if not rec:
        return []
    return [{"name": n, "size": sz, "dir": isdir, "path": os.path.join(path, n)} for n, sz, isdir in rec["kids"]]


def _disk_summary() -> str:
    d = _disk_snapshot()
    st = d.get("state")
    if st == "idle":
        return "I haven't scanned a drive yet. Ask me to check my disk space."
    if st == "error":
        return d.get("error") or "The disk scan failed."
    u = d.get("usage") or {}
    head = (f"Drive {d.get('drive', '')} is {u.get('percent', 0):.0f} percent full with {_fmt(u.get('free', 0))} free."
            if u else "")
    if st != "done":
        return f"{head} Still scanning: {d.get('files', 0):,} files so far. Ask again in a minute."
    parts = [head]
    if d.get("tops"):
        parts.append("Biggest folders: " + ", ".join(f"{t['name']} {_fmt(t['size'])}" for t in d["tops"][:4]) + ".")
    if d.get("big"):
        parts.append("Biggest files: " + ", ".join(f"{b['name']} {_fmt(b['size'])}" for b in d["big"][:3]) + ".")
    safe = [c for c in d.get("clean") or [] if c["kind"] == "safe"]
    if safe:
        parts.append(f"About {_fmt(sum(c['size'] for c in safe))} looks safe to clean: "
                     + ", ".join(f"{c['label']} {_fmt(c['size'])}" for c in safe[:3]) + ".")
    if d.get("advice"):
        parts.append(d["advice"][0])
    parts.append("Everything is on screen. I haven't deleted anything.")
    return " ".join(p for p in parts if p)


def _disk_job(drive: str):
    root = _disk_root(drive)
    letter = root.rstrip("\\/:").upper() if os.name == "nt" else "/"
    with _disk_lock:
        busy = _disk.get("state") in ("scanning", "finishing")
        fresh = (_disk.get("state") == "done" and _disk.get("root") == root
                 and time.time() - _disk.get("finished", 0) < 600)
    if not busy and not fresh:
        with _disk_lock:
            _disk.clear()
            _disk.update(state="scanning", drive=letter + (":" if os.name == "nt" else ""), root=root,
                         files=0, bytes=0, tops=[], big=[], clean=[], advice=[], layout=None,
                         volumes=[], elapsed=0.0, partial=False, finished=0.0)
        def go():
            try:
                _scan_drive(root, letter)
            except Exception as e:  # noqa: BLE001
                with _disk_lock:
                    _disk.update(state="error", error=f"The scan stopped ({type(e).__name__}).")
            finally:
                with _disk_lock:
                    _disk["finished"] = time.time()
        threading.Thread(target=go, daemon=True).start()
    import psutil
    u = psutil.disk_usage(root)
    spoken = (f"Drive {letter}: is {u.percent:.0f} percent full, {_fmt(u.free)} free of {_fmt(u.total)}. "
              f"I'm scanning it now to see what is using the space. That takes a minute or two, and the results "
              f"will appear on screen. Ask me what the disk scan found when it's done. I won't delete anything.")
    return {}, spoken


# --------------------------------------------------------------------------
# The local web server
# --------------------------------------------------------------------------
class _Handler(BaseHTTPRequestHandler):
    server_version = "SelfPanels/1.0"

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
                with _lock:
                    _last_poll = time.time()
                    cmds = _cmds[:]
                    _cmds.clear()
                return self._send(200, json.dumps({"commands": cmds}).encode("utf-8"))
            if u.path == "/api/news":
                topic = (q.get("topic", [""])[0] or "").strip()[:80]
                try:
                    payload, _spoken = _news_job(topic)
                except LookupError as e:
                    payload = {"error": str(e)}
                return self._send(200, json.dumps(payload).encode("utf-8"))
            if u.path == "/api/system":
                return self._send(200, json.dumps(_system_payload()).encode("utf-8"))
            if u.path == "/api/disk":
                return self._send(200, json.dumps(_disk_snapshot()).encode("utf-8"))
            if u.path == "/api/disk/children":
                return self._send(200, json.dumps({"kids": _disk_children(q.get("path", [""])[0])}).encode("utf-8"))
            if u.path == "/api/close":
                self._send(200, b'{"ok":true}')
                threading.Thread(target=_close_window, daemon=True).start()
                return
            return self._send(404, b"not found", "text/plain")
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
        url = f"http://127.0.0.1:{_port}/?t={_token}"
    try:                                       # prime CPU counters so the first reading means something
        import psutil
        psutil.cpu_percent(None)
        psutil.cpu_percent(None, percpu=True)
    except Exception:
        pass
    return url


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
    global _proc
    exe = _browser_exe()
    if exe:
        profile = os.path.join(tempfile.gettempdir(), "self_panels_profile")
        try:
            _proc = subprocess.Popen(
                [exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1100,720",
                 "--no-first-run", "--no-default-browser-check", "--disable-extensions"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            _proc = None
    webbrowser.open(url)


def _close_window() -> None:
    global _proc, _last_poll
    if _proc is not None and _proc.poll() is None:
        try:
            _proc.terminate()
        except Exception:
            pass
    _proc = None
    with _lock:
        _last_poll = 0.0


def _window_alive() -> bool:
    return time.time() - _last_poll < ALIVE_SECONDS


def _push(**cmd) -> None:
    with _lock:
        _cmds.append(cmd)


def _ensure_window() -> bool:
    url = _ensure_server()
    if _window_alive():
        return False
    with _lock:
        _cmds.clear()
    _open_window(url)
    return True


# --------------------------------------------------------------------------
# Plugin entry point
# --------------------------------------------------------------------------
ALIASES = {
    "weather": "weather", "weather_report": "weather", "forecast": "weather", "temperature": "weather",
    "system": "system", "system_status": "system", "status": "system", "diagnostics": "system",
    "diagnose": "system", "pc": "system", "computer": "system", "health": "system",
    "news": "news", "headlines": "news", "read_news": "news",
    "watch": "watch", "stream": "watch", "streaming": "watch", "media": "watch",
    "movies": "watch", "film": "watch", "football": "watch", "sports": "watch",
    "live_sports": "watch", "wrestling": "watch", "live": "watch", "live_tv": "watch", "tv": "watch",
    "info": "info", "search": "info", "lookup": "info", "research": "info", "about": "info",
    "wiki": "info", "close": "close", "hide": "close", "dismiss": "close", "stop": "close",
    "disk": "disk", "storage": "disk", "space": "disk", "disk_space": "disk", "drive": "disk",
    "cleanup": "disk", "partitions": "disk", "partition": "disk", "c_drive": "disk", "scan_disk": "disk",
    "disk_result": "disk_result", "scan_result": "disk_result", "disk_status": "disk_result",
    "disk_report": "disk_result",
}

PLUGIN = {
    "name": "holo_panels",
    "description": (
        "Shows rich holographic visual panels on screen while Self speaks a short summary. "
        "ALWAYS prefer this for: the weather in a city or country (panel=weather, place=...), "
        "a computer / system status or problem check (panel=system), reading the news "
        "(panel=news, topic=optional like tech, business, sports, africa or a keyword) with "
        "browsable categories, headline search, pictures and videos; media requests to watch/search "
        "football, wrestling, movies, or live TV (panel=watch, optional query=title, team, event, or sport); "
        "looking something up (panel=info, "
        "query=...) which shows a photo gallery and summary, and disk space / storage / the C drive "
        "being full / what is using my space / partitions (panel=disk, optional drive=C) which scans the "
        "drive read-only and shows the layout, the biggest folders and files, safe things to clean "
        "and partition advice; later use panel=disk_result to report what the scan found. "
        "The Watch Studio opens official provider destinations, searches YouTube, or plays YouTube videos and direct HTTPS video URLs. "
        "Use panel=close to dismiss it. "
        "Examples: 'show me the weather in Ghana', 'check my system', 'any problems with my "
        "PC?', 'read me the news', 'tell me about the Eiffel Tower'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "panel": {"type": "STRING",
                      "description": "weather, system, news, info, watch (streaming/media), disk, disk_result or close."},
            "drive": {"type": "STRING",
                      "description": "For disk: the drive letter, e.g. C. Defaults to the Windows drive."},
            "place": {"type": "STRING",
                      "description": "For weather: a city or country, e.g. Accra or Ghana."},
            "topic": {"type": "STRING",
                      "description": "For news: optional topic (world, tech, business, sports, "
                                     "science, health, entertainment, africa) or a keyword."},
            "query": {"type": "STRING",
                      "description": "For info: what to look up. For watch: optional film, match, event or stream search."},
            "units": {"type": "STRING",
                      "description": "For weather: celsius (default) or fahrenheit."},
        },
        "required": ["panel"],
    },
}


def _start_job(panel: str, label: str, fn) -> str:
    """Run the slow work on a thread. Wait a few seconds so Self can read the
    result aloud; otherwise it simply appears on screen when it is ready."""
    box: dict = {}
    done = threading.Event()
    _push(cmd="loading", label=label)

    def work():
        try:
            payload, spoken = fn()
            _push(cmd="show", panel=panel, data=payload)
            box["spoken"] = spoken
        except LookupError as e:
            _push(cmd="error", msg=str(e))
            box["spoken"] = str(e)
        except Exception as e:  # noqa: BLE001
            msg = f"I couldn't get that ({type(e).__name__}). Check your internet."
            _push(cmd="error", msg=msg)
            box["spoken"] = msg
        finally:
            done.set()

    threading.Thread(target=work, daemon=True).start()
    if done.wait(WAIT_SECONDS):
        return box.get("spoken", "")
    return "I'm pulling that up now. It will appear on screen in a moment."


def _run(parameters: dict, player) -> str:
    raw = str(parameters.get("panel") or parameters.get("action") or "").strip().lower().replace(" ", "_").replace("-", "_")
    panel = ALIASES.get(raw)
    if panel is None:
        place = str(parameters.get("place") or "").strip()
        panel = "weather" if place else "news" if parameters.get("topic") else "info" if parameters.get("query") else ""
    if panel == "":
        return "I can show the weather, system status, the news, a streaming Watch Studio, or look something up."

    if panel == "close":
        _close_window()
        return "Closed."
    if panel == "disk_result":
        return _disk_summary()
    if panel == "disk":
        drive = str(parameters.get("drive") or "").strip()
        try:
            _disk_root(drive)
        except (ValueError, LookupError) as e:
            return str(e)
        _ensure_window()
        return _start_job("disk", "DISK ANALYSIS", lambda: _disk_job(drive))

    if panel == "weather":
        place = str(parameters.get("place") or "").strip()
        if not place:
            return "Which city or country should I show the weather for?"
        fahr = str(parameters.get("units") or "").lower().startswith("f")
        _ensure_window()
        return _start_job("weather", f"WEATHER · {place.upper()}", lambda: _weather_job(place, fahr))
    if panel == "system":
        _ensure_window()
        return _start_job("system", "SYSTEM DIAGNOSTICS", _system_job)
    if panel == "watch":
        query = str(parameters.get("query") or parameters.get("topic") or "").strip()[:120]
        _ensure_window()
        _push(cmd="show", panel="watch", data={"query": query})
        return "Watch Studio is open. Use the official links or YouTube search; live events vary by region and provider."
    if panel == "news":
        topic = str(parameters.get("topic") or parameters.get("query") or "").strip()
        _ensure_window()
        return _start_job("news", "NEWS · " + (topic.upper() or "TOP STORIES"), lambda: _news_job(topic))
    query = str(parameters.get("query") or parameters.get("topic") or parameters.get("place") or "").strip()
    if not query:
        return "What should I look up?"
    _ensure_window()
    return _start_job("info", "SEARCHING · " + query.upper(), lambda: _info_job(query))


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        return _run(parameters or {}, player)
    except Exception as e:  # noqa: BLE001 - run() must never raise
        return f"The visual panel hit a problem ({type(e).__name__})."


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>SELF</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--c:#35b6ff;--c2:#7fdcff;--bg:#030a14;--red:#ff4d4d;--amb:#ffb02e;--grn:#37e08a}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:radial-gradient(ellipse at 50% 30%,#0a2347 0%,#050f20 55%,#02060d 100%);
 color:#d6f1ff;font-family:Bahnschrift,"Segoe UI",Arial,sans-serif;overflow:hidden}
body:before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.5;
 background:repeating-linear-gradient(0deg,rgba(80,170,255,.04) 0 1px,transparent 1px 3px)}
body:after{content:"";position:fixed;inset:-30%;pointer-events:none;opacity:.2;
 background:radial-gradient(ellipse at 20% 30%,rgba(53,182,255,.18),transparent 40%),radial-gradient(ellipse at 80% 70%,rgba(70,80,255,.14),transparent 42%);
 animation:ambient 24s ease-in-out infinite alternate}
@keyframes ambient{to{transform:translate3d(3%,2%,0) scale(1.04)}}
#root{position:absolute;inset:0;padding:26px 30px;overflow:auto;scroll-behavior:smooth;scrollbar-color:rgba(53,182,255,.55) rgba(5,22,48,.5);scrollbar-width:thin}
#root::-webkit-scrollbar,.list::-webkit-scrollbar,.topics::-webkit-scrollbar,.vids::-webkit-scrollbar{width:7px;height:7px}
#root::-webkit-scrollbar-thumb,.list::-webkit-scrollbar-thumb,.topics::-webkit-scrollbar-thumb,.vids::-webkit-scrollbar-thumb{background:rgba(53,182,255,.42);border-radius:8px}
#root::-webkit-scrollbar-track,.list::-webkit-scrollbar-track,.topics::-webkit-scrollbar-track,.vids::-webkit-scrollbar-track{background:rgba(5,22,48,.38)}
.panel{position:relative;max-width:1060px;margin:0 auto;padding:20px 26px 24px;
 background:linear-gradient(180deg,rgba(14,48,92,.88),rgba(7,26,52,.92));border:1px solid rgba(53,182,255,.25);
 box-shadow:0 0 60px rgba(30,120,255,.22) inset,0 0 40px rgba(20,100,220,.25);animation:in .35s ease;transition:box-shadow .3s ease,border-color .3s ease}
.panel:hover{border-color:rgba(53,182,255,.48);box-shadow:0 0 70px rgba(30,120,255,.28) inset,0 0 48px rgba(20,100,220,.32)}
@keyframes in{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.panel:before,.panel:after{content:"";position:absolute;width:30px;height:30px;border:3px solid var(--c)}
.panel:before{top:-2px;left:-2px;border-right:0;border-bottom:0}
.panel:after{bottom:-2px;right:-2px;border-left:0;border-top:0}
.hd{display:flex;align-items:center;justify-content:space-between;gap:14px}
.hd h1{margin:0;font-size:30px;font-weight:700;letter-spacing:.03em;text-shadow:0 0 14px rgba(80,180,255,.6)}
.live{font-size:12px;letter-spacing:.12em;color:#ffd0d0;display:flex;align-items:center;gap:6px}
.live i{width:9px;height:9px;border-radius:50%;background:var(--red);box-shadow:0 0 8px var(--red);animation:bl 1.2s infinite}
@keyframes bl{50%{opacity:.35}}
.x{background:rgba(53,182,255,.18);border:1px solid var(--c);color:#fff;width:34px;height:34px;font-size:18px;cursor:pointer;transition:transform .2s ease,background .2s ease,box-shadow .2s ease}
.x:hover{background:rgba(53,182,255,.4);transform:rotate(90deg);box-shadow:0 0 14px rgba(53,182,255,.4)}
.sub{margin:8px 0 14px;padding-bottom:8px;font-size:12px;color:#93b9d4;letter-spacing:.04em;position:relative;border-bottom:1px solid rgba(53,182,255,.25)}
.sub:after{content:"";position:absolute;left:0;bottom:-1px;width:30%;height:3px;background:var(--c);box-shadow:0 0 10px var(--c)}
.mut{color:#8fb4cf}.big{font-size:84px;font-weight:700;line-height:1;text-shadow:0 0 22px rgba(120,200,255,.6)}
/* weather */
.wx-top{display:grid;grid-template-columns:1.1fr 1fr;gap:26px;align-items:center;margin-bottom:10px}
.wx-now{display:flex;align-items:center;gap:26px}.wx-now svg{width:130px;height:130px;filter:drop-shadow(0 0 14px rgba(160,210,255,.7))}
.cond{color:var(--c);font-size:19px;font-weight:700;letter-spacing:.04em;margin-top:6px}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:12px 22px;padding:16px 20px;background:rgba(5,22,48,.7);border:1px solid rgba(53,182,255,.3)}
.stats b{display:block;font-size:10px;letter-spacing:.1em;color:#7fa6c4;margin-bottom:3px}.stats span{font-size:20px;font-weight:700}
.chart{margin:8px 0 2px}.chart svg{width:100%;height:130px}
.hrs{position:relative;height:18px;font-size:10px;color:#6f93ad;margin-bottom:12px}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:10px}
.day{padding:9px 6px;text-align:center;background:rgba(6,26,56,.7);border:1px solid rgba(53,182,255,.22);font-size:12px;transition:transform .2s ease,border-color .2s ease,box-shadow .2s ease}
.day:hover{transform:translateY(-4px);border-color:var(--c);box-shadow:0 8px 22px rgba(0,0,0,.22),0 0 14px rgba(53,182,255,.16)}
.day.today{border-color:var(--c);box-shadow:0 0 14px rgba(53,182,255,.45) inset;background:rgba(20,70,130,.55)}
.day svg{width:38px;height:38px}.day small{display:block;font-size:9px;color:#7fa6c4;letter-spacing:.06em}
.bar{height:4px;background:rgba(53,182,255,.18);margin:4px 8px}.bar i{display:block;height:100%;background:var(--c)}
/* system */
.gs{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:6px 0 16px}
.g{text-align:center;transition:transform .22s ease,filter .22s ease}.g:hover{transform:translateY(-4px);filter:brightness(1.12)}.g svg{width:100%;max-width:190px;filter:drop-shadow(0 0 10px rgba(53,182,255,.45))}.g small{display:block;margin-top:2px;font-size:12px;color:#9dc0d8}
.two{display:grid;grid-template-columns:1.25fr 1fr;gap:16px}
.box{padding:12px 14px;background:rgba(5,22,48,.7);border:1px solid rgba(53,182,255,.3);min-height:190px;transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease}
.box:hover{transform:translateY(-2px);border-color:rgba(53,182,255,.55);box-shadow:0 8px 24px rgba(0,0,0,.18)}
.tabs{display:flex;gap:14px;font-size:11px;letter-spacing:.1em;margin-bottom:8px}.tabs span{cursor:pointer;color:#6f93ad;padding:2px 6px}.tabs .on{background:rgba(53,182,255,.25);color:#fff}
.nets{display:flex;gap:26px;margin-bottom:8px}.nets b{display:block;font-size:10px;letter-spacing:.1em;color:#7fa6c4}.nets span{font-size:19px;font-weight:700}
.pr{display:grid;grid-template-columns:1fr 90px 60px;gap:8px;align-items:center;font-size:12px;padding:2px 0}.pr .bar{margin:0}
.alert{margin-top:14px;padding:10px 14px;border:1px solid var(--red);background:rgba(120,20,20,.35);font-size:13px;line-height:1.5}
.alert.ok{border-color:var(--grn);background:rgba(10,90,50,.3)}
/* news + info */
.nw{display:grid;grid-template-columns:1.5fr 1fr;gap:16px}
.hero{position:relative;min-height:320px;border:1px solid rgba(53,182,255,.35);overflow:hidden;background:#071a33;cursor:pointer}
.hero img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:.85;animation:heroReveal .65s ease both,heroDrift 24s ease-in-out infinite alternate}
@keyframes heroReveal{from{opacity:0;transform:scale(1.04)}to{opacity:.85;transform:scale(1)}}
@keyframes heroDrift{to{transform:scale(1.055)}}
.hero .cap{position:absolute;left:0;right:0;bottom:0;padding:34px 16px 14px;background:linear-gradient(transparent,rgba(2,8,18,.95))}
.hero .cap>*{animation:capIn .45s ease both}.hero .cap h2{animation-delay:.06s}.hero .cap p{animation-delay:.12s}
@keyframes capIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.hero h2{margin:0 0 6px;font-size:22px;line-height:1.25;text-shadow:0 2px 8px #000}.hero p{margin:0;font-size:13px;color:#bcd9ec}
.tag{display:inline-block;font-size:10px;letter-spacing:.12em;padding:2px 7px;background:rgba(53,182,255,.3);border:1px solid var(--c);margin-bottom:6px}
.list{display:flex;flex-direction:column;gap:10px;max-height:330px;overflow:auto;padding-right:4px;scroll-behavior:smooth;scroll-snap-type:y proximity;overscroll-behavior:contain}
.row{display:grid;grid-template-columns:96px 1fr;gap:10px;padding:6px;background:rgba(6,26,56,.7);border:1px solid rgba(53,182,255,.2);cursor:pointer;animation:rowIn .35s ease both;transition:transform .18s ease,border-color .18s ease,background .18s ease}
@keyframes rowIn{from{opacity:0;transform:translateX(10px)}to{opacity:1;transform:none}}
.row:hover,.row.on{border-color:var(--c);background:rgba(20,70,130,.5);transform:translateX(5px) scale(1.005);box-shadow:0 5px 20px rgba(0,0,0,.2)}
.row{scroll-snap-align:start}
.row img{width:96px;height:64px;object-fit:cover;background:#0a2347}.row b{display:block;font-size:13px;line-height:1.3}.row small{color:#7fa6c4;font-size:10px;letter-spacing:.06em}
.news-tools{display:flex;flex-direction:column;gap:8px;margin:0 0 10px}
.topics{display:flex;gap:6px;overflow:auto;scrollbar-width:none;padding:2px 1px;min-width:0;scroll-behavior:smooth;scroll-snap-type:x proximity;overscroll-behavior-x:contain}
.topics::-webkit-scrollbar{display:none}
.topic{flex:0 0 auto;padding:7px 10px;background:rgba(5,22,48,.75);border:1px solid rgba(53,182,255,.25);color:#92b7d1;font:inherit;font-size:10px;letter-spacing:.08em;cursor:pointer;transition:all .2s ease;scroll-snap-align:start}
.topic:hover,.topic.on{color:#fff;border-color:var(--c);background:rgba(53,182,255,.23);box-shadow:0 0 12px rgba(53,182,255,.18);transform:translateY(-2px)}
.news-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px}
.news-search{display:flex;flex:1;gap:5px;max-width:520px}
.news-search input{width:100%;min-width:0;padding:7px 9px;border:1px solid rgba(53,182,255,.3);background:rgba(2,10,23,.8);color:#e6f6ff;font:inherit;font-size:11px;outline:none}
.news-search input:focus{border-color:var(--c);box-shadow:0 0 10px rgba(53,182,255,.2)}
.news-search button,.story-control{padding:7px 10px;border:1px solid rgba(53,182,255,.45);background:rgba(53,182,255,.16);color:#dff3ff;font:inherit;font-size:10px;letter-spacing:.06em;cursor:pointer}
.news-search button:hover,.story-control:hover{background:rgba(53,182,255,.35);border-color:var(--c);transform:translateY(-1px);box-shadow:0 4px 14px rgba(53,182,255,.14)}
.news-search button,.story-control{transition:transform .18s ease,background .18s ease,border-color .18s ease,box-shadow .18s ease}
.news-meta{display:flex;justify-content:space-between;align-items:center;gap:10px;margin:2px 0 8px;color:#7fa6c4;font-size:10px;letter-spacing:.08em}
.news-meta .ready{color:#8ce7b4}.news-meta .ready:before{content:"";display:inline-block;width:6px;height:6px;margin-right:6px;border-radius:50%;background:var(--grn);box-shadow:0 0 8px var(--grn);animation:bl 1.5s infinite}
.story-controls{display:flex;align-items:center;gap:6px;margin:0 0 8px}
.story-count{min-width:48px;text-align:center;color:#8fb4cf;font-size:10px;letter-spacing:.08em}
.auto-track{height:2px;flex:1;background:rgba(53,182,255,.16);overflow:hidden}
.auto-track i{display:block;width:100%;height:100%;background:var(--c);transform-origin:left;animation:progress 9s linear infinite}
.auto-track.paused i{animation-play-state:paused}
@keyframes progress{from{transform:scaleX(0)}to{transform:scaleX(1)}}
.vids{display:flex;gap:12px;margin-top:14px;overflow:auto;padding:3px 3px 10px;scroll-behavior:smooth;scroll-snap-type:x proximity;overscroll-behavior-x:contain}
.vid{position:relative;flex:0 0 190px;cursor:pointer;border:1px solid rgba(53,182,255,.3);transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease;scroll-snap-align:start}
.vid:hover{transform:translateY(-5px) scale(1.02);border-color:var(--c);box-shadow:0 10px 24px rgba(0,0,0,.3),0 0 15px rgba(53,182,255,.2)}
.vid img{width:100%;height:107px;object-fit:cover;display:block}.vid b{display:block;font-size:11px;padding:5px 6px;line-height:1.3}
.vid:after{content:"\25B6";position:absolute;left:8px;top:8px;width:26px;height:26px;line-height:26px;text-align:center;background:rgba(255,40,40,.85);border-radius:50%;font-size:11px}
.sec{font-size:11px;letter-spacing:.14em;color:#7fa6c4;margin:16px 0 8px}
.gal{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.gal img{width:100%;height:110px;object-fit:cover;border:1px solid rgba(53,182,255,.3);cursor:pointer;transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease}.gal img:hover{transform:translateY(-4px) scale(1.025);border-color:var(--c);box-shadow:0 8px 22px rgba(0,0,0,.3)}
.info{display:grid;grid-template-columns:1.1fr 1fr;gap:20px}.info .hero{min-height:300px}.ext{font-size:15px;line-height:1.6;color:#dff3ff}
.btn{display:inline-block;margin:12px 10px 0 0;padding:8px 14px;border:1px solid var(--c);color:#fff;background:rgba(53,182,255,.18);text-decoration:none;font-size:12px;letter-spacing:.08em;cursor:pointer;transition:transform .18s ease,background .18s ease,box-shadow .18s ease}
.btn:hover{background:rgba(53,182,255,.4);transform:translateY(-2px);box-shadow:0 6px 18px rgba(53,182,255,.2)}
.dtop{display:grid;grid-template-columns:190px 1fr;gap:22px;align-items:center;margin-bottom:14px}
.strip{display:flex;gap:3px;height:48px}
.seg{position:relative;display:flex;align-items:center;justify-content:center;min-width:34px;font-size:11px;letter-spacing:.04em;border:1px solid rgba(53,182,255,.5);background:rgba(20,70,130,.55);overflow:hidden;white-space:nowrap;padding:0 4px}
.seg.target{background:rgba(53,182,255,.6);border-color:#fff;box-shadow:0 0 12px rgba(53,182,255,.6)}
.seg.free{background:repeating-linear-gradient(45deg,rgba(255,176,46,.28) 0 6px,rgba(255,176,46,.08) 6px 12px);border-color:var(--amb);color:#ffd9a0}
.seg.sys,.seg.recovery{background:rgba(110,130,150,.35);border-color:#6c8fa8;color:#cfe0ee}
.drow{display:grid;grid-template-columns:1.1fr 1.6fr 64px;gap:10px;align-items:center;font-size:12px;padding:4px 4px;cursor:pointer;border-bottom:1px solid rgba(53,182,255,.1)}
.drow.file{cursor:default}.drow:hover{background:rgba(53,182,255,.12)}.drow span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.crumb{font-size:11px;color:#8fb4cf;margin-bottom:6px;min-height:16px}.crumb a{color:#fff;cursor:pointer;text-decoration:underline;margin-left:8px}
.cl{display:grid;grid-template-columns:1fr 70px;gap:2px 12px;padding:8px 0;border-bottom:1px solid rgba(53,182,255,.15);font-size:13px}
.cl small{grid-column:1/3;color:#8fb4cf;font-size:11px}.tg{font-size:9px;letter-spacing:.1em;padding:1px 6px;margin-left:8px;border:1px solid var(--grn);color:#9df0c4}
.tg.review{border-color:var(--amb);color:#ffd9a0}.tg.info{border-color:#6c8fa8;color:#cfe0ee}
.adv p{margin:0 0 8px;font-size:13px;line-height:1.55;color:#dff3ff}
#player{position:fixed;inset:0;background:rgba(2,6,13,.92);display:none;align-items:center;justify-content:center;flex-direction:column;z-index:9}
#player iframe,#player video{width:min(900px,92vw);aspect-ratio:16/9;max-height:72vh;border:1px solid var(--c);background:#000;object-fit:contain}
#player video{display:none}
#lb{position:fixed;inset:0;background:rgba(2,6,13,.94);display:none;align-items:center;justify-content:center;flex-direction:column;z-index:9}
#lb img{max-width:92vw;max-height:80vh;border:1px solid var(--c)}
.load{text-align:center;padding:90px 0}.load .ring{width:90px;height:90px;margin:0 auto 22px;border:3px solid rgba(53,182,255,.2);border-top-color:var(--c);border-radius:50%;animation:sp 1s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.idle{text-align:center;padding:140px 0;color:#6f93ad;letter-spacing:.4em}
.watch-intro{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:12px 16px;margin-bottom:12px;background:linear-gradient(110deg,rgba(53,182,255,.16),rgba(53,182,255,.04));border:1px solid rgba(53,182,255,.26);overflow:hidden}
.watch-intro b{display:block;color:#fff;font-size:15px;letter-spacing:.08em}.watch-intro small{display:block;margin-top:5px;color:#9dc0d8;font-size:11px;line-height:1.5}
.watch-pulse{flex:0 0 auto;width:38px;height:38px;border:1px solid rgba(53,182,255,.65);border-radius:50%;display:grid;place-items:center;color:var(--c2);box-shadow:0 0 20px rgba(53,182,255,.22);animation:watchPulse 2.4s ease-in-out infinite}
@keyframes watchPulse{50%{transform:scale(1.08);box-shadow:0 0 28px rgba(53,182,255,.4)}}
.watch-cats{display:flex;gap:7px;overflow:auto;padding:3px 3px 8px;scroll-behavior:smooth;scroll-snap-type:x proximity;overscroll-behavior-x:contain}
.watch-cat{flex:0 0 auto;padding:8px 13px;border:1px solid rgba(53,182,255,.26);background:rgba(5,22,48,.72);color:#9dc0d8;font:inherit;font-size:10px;letter-spacing:.1em;cursor:pointer;transition:all .2s ease;scroll-snap-align:start}
.watch-cat:hover,.watch-cat.on{color:#fff;border-color:var(--c);background:rgba(53,182,255,.22);box-shadow:0 0 14px rgba(53,182,255,.2);transform:translateY(-2px)}
.watch-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:4px 0 16px}
.watch-card{position:relative;display:flex;flex-direction:column;min-height:112px;padding:13px 14px;text-decoration:none;color:#dff3ff;background:linear-gradient(145deg,rgba(9,35,69,.9),rgba(4,18,39,.86));border:1px solid rgba(53,182,255,.24);overflow:hidden;animation:cardRise .42s ease both;transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease}
.watch-card:after{content:"";position:absolute;top:-60%;left:-75%;width:45%;height:220%;transform:rotate(22deg);background:linear-gradient(90deg,transparent,rgba(255,255,255,.09),transparent);transition:left .45s ease;pointer-events:none}
.watch-card:hover{transform:translateY(-4px);border-color:var(--c);box-shadow:0 10px 28px rgba(0,0,0,.25),0 0 18px rgba(53,182,255,.16)}
.watch-card:hover:after{left:140%}
.watch-card b{font-size:13px;letter-spacing:.05em}.watch-card small{margin-top:6px;color:#8fb4cf;font-size:11px;line-height:1.45}.watch-card em{margin-top:auto;padding-top:10px;color:var(--c2);font-size:9px;font-style:normal;letter-spacing:.1em}
@keyframes cardRise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.watch-tools{display:grid;grid-template-columns:1fr 1fr;gap:12px}.watch-tool{padding:13px 14px;background:rgba(5,22,48,.7);border:1px solid rgba(53,182,255,.25)}
.watch-tool h2{margin:0 0 8px;color:#fff;font-size:12px;letter-spacing:.12em}.watch-tool p{margin:0 0 9px;color:#8fb4cf;font-size:10px;line-height:1.5}
.watch-form{display:flex;gap:6px}.watch-form input{flex:1;min-width:0;padding:9px 10px;border:1px solid rgba(53,182,255,.3);background:rgba(2,10,23,.8);color:#e6f6ff;font:inherit;font-size:11px;outline:none}
.watch-form input:focus{border-color:var(--c);box-shadow:0 0 10px rgba(53,182,255,.2)}.watch-form button{padding:8px 11px;border:1px solid rgba(53,182,255,.45);background:rgba(53,182,255,.16);color:#dff3ff;font:inherit;font-size:10px;letter-spacing:.06em;cursor:pointer;transition:all .18s ease}
.watch-form button:hover{background:rgba(53,182,255,.35);border-color:var(--c);transform:translateY(-1px)}
.watch-hint{min-height:14px;margin-top:7px;color:#8fb4cf;font-size:10px}.watch-hint.err{color:#ffb0a8}
@media(hover:hover){.seg:hover{filter:brightness(1.2);transform:translateY(-2px)}.drow:not(.file):hover{transform:translateX(3px);transition:transform .16s ease,background .16s ease}}
button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid var(--c2);outline-offset:2px}
@media(max-width:900px){.wx-top,.two,.nw,.info{grid-template-columns:1fr}.gs{grid-template-columns:1fr 1fr}.days{grid-template-columns:repeat(4,1fr)}.news-actions{width:100%}.news-search{max-width:none}}
@media(max-width:700px){.watch-grid{grid-template-columns:1fr 1fr}.watch-tools{grid-template-columns:1fr}.watch-intro{align-items:flex-start}.panel{padding:16px 16px 20px}}
@media(max-width:480px){.watch-grid{grid-template-columns:1fr}.watch-form{flex-wrap:wrap}.watch-form button{flex:1}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation-duration:.01ms!important;animation-iteration-count:1!important;scroll-behavior:auto!important;transition-duration:.01ms!important}}
</style></head><body>
<div id="root"></div>
<div id="player"><iframe id="pf" allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe><video id="mv" controls playsinline preload="metadata"></video><a class="btn" id="pyt" target="_blank" rel="noopener noreferrer">OPEN SOURCE IN TAB</a><a class="btn" id="pcl">CLOSE VIDEO</a></div>
<div id="lb"><img id="lbi" alt=""><a class="btn" id="lbc">CLOSE</a></div>
<script>
(function(){
const TOKEN="__TOKEN__";
const $=id=>document.getElementById(id);
async function api(path){const r=await fetch(path+(path.indexOf('?')>=0?'&':'?')+'t='+TOKEN);if(!r.ok)throw new Error('HTTP '+r.status);return r.json();}
function h(tag,props,...kids){
  const e=document.createElement(tag);
  if(props)for(const k in props){const v=props[k];
    if(k==='class')e.className=v;else if(k==='text')e.textContent=v;else if(k==='html')e.innerHTML=v;
    else if(k.slice(0,2)==='on')e.addEventListener(k.slice(2),v);
    else if(v!=null&&v!==false)e.setAttribute(k,v);}
  for(const c of kids){if(c==null||c===false)continue;e.appendChild(typeof c==='string'?document.createTextNode(c):c);}
  return e;
}
const safeUrl=u=>/^https?:\/\//i.test(u||'')?u:'';
function pic(src,fb,cls){
  const i=h('img',{class:cls||'',referrerpolicy:'no-referrer',alt:''});
  let f=fb;
  i.addEventListener('error',()=>{if(f&&i.src!==f){const n=f;f=null;i.src=n;}else i.style.visibility='hidden';});
  i.src=safeUrl(src)||safeUrl(fb);
  return i;
}
const S={timers:[],sys:{hist:[],tab:'cpu',last:null}};
function stopTimers(){S.timers.forEach(clearInterval);S.timers=[];}
const num=(v,d)=>(v==null||isNaN(v))?'--':Number(v).toFixed(d||0);

// ---------- frame ----------
function frame(title,subtitle,body,extraClass){
  const subEl=h('div',{class:'sub',text:subtitle||''});
  const p=h('div',{class:'panel '+(extraClass||'')},
    h('div',{class:'hd'},h('h1',{text:title}),
      h('div',{style:'display:flex;align-items:center;gap:16px'},
        h('div',{class:'live'},h('i'),'LIVE'),
        h('button',{class:'x',text:'\u2715',onclick:closeAll}))),
    subEl,body);
  S.subEl=subEl;
  const r=$('root');r.replaceChildren(p);return p;
}
function closeAll(){stopTimers();fetch('/api/close?t='+TOKEN).catch(()=>{});try{window.close();}catch(e){}}
function fit(){
  const r=$('root'),p=r&&r.firstElementChild;
  if(!p||!p.style||!r.scrollHeight||!r.clientHeight)return;
  p.style.zoom=1;
  const need=r.scrollHeight-52,have=r.clientHeight-52;       // 52 = top + bottom padding of #root
  if(need>have&&have>0)p.style.zoom=Math.max(0.5,have/need).toFixed(3);
}
window.addEventListener('resize',fit);
function renderIdle(){$('root').replaceChildren(h('div',{class:'idle',text:'S E L F'}));}
function renderLoading(label){stopTimers();$('root').replaceChildren(h('div',{class:'load'},h('div',{class:'ring'}),h('div',{class:'mut',text:'ACQUIRING DATA'}),h('div',{style:'margin-top:8px;font-size:18px',text:label||''})));}
function renderError(msg){stopTimers();frame('NO DATA','',h('div',{class:'alert',text:msg||'Something went wrong.'}));}

// ---------- weather icons (static markup only) ----------
const CLOUD='<path d="M18 48h30a11 11 0 0 0 1-22 15 15 0 0 0-28-4 12 12 0 0 0-3 26z" fill="#f4f8ff"/>';
function sunSvg(cx,cy,r,rays){let s='<circle cx="'+cx+'" cy="'+cy+'" r="'+r+'" fill="#ffd24a"/>';
  if(rays)for(let a=0;a<8;a++){const t=a*Math.PI/4,x1=cx+Math.cos(t)*(r+4),y1=cy+Math.sin(t)*(r+4),x2=cx+Math.cos(t)*(r+9),y2=cy+Math.sin(t)*(r+9);
    s+='<line x1="'+x1.toFixed(1)+'" y1="'+y1.toFixed(1)+'" x2="'+x2.toFixed(1)+'" y2="'+y2.toFixed(1)+'" stroke="#ffd24a" stroke-width="3" stroke-linecap="round"/>';}
  return s;}
const MOON='<path d="M40 8a22 22 0 1 0 16 36 18 18 0 0 1-16-36z" fill="#dfe8ff"/>';
function icon(code,day){
  const body=(inner)=>'<svg viewBox="0 0 64 64">'+inner+'</svg>';
  const sky=day?sunSvg(22,22,9,true):'<g transform="translate(-14,-6) scale(.8)">'+MOON+'</g>';
  if(code===0||code===1)return body(day?sunSvg(32,32,13,true):MOON);
  if(code===2)return body(sky+CLOUD);
  if(code===3)return body(CLOUD);
  if(code===45||code===48)return body(CLOUD+'<path d="M16 54h32M20 59h26" stroke="#aac4de" stroke-width="3" stroke-linecap="round"/>');
  if((code>=71&&code<=77)||code===85||code===86)return body(CLOUD+'<circle cx="24" cy="56" r="2.6" fill="#fff"/><circle cx="34" cy="59" r="2.6" fill="#fff"/><circle cx="44" cy="56" r="2.6" fill="#fff"/>');
  if(code>=95)return body(CLOUD+'<path d="M34 46l-8 12h7l-3 8 11-14h-7z" fill="#ffd24a"/>');
  if(code>=51)return body(CLOUD+'<path d="M24 52l-3 7M34 52l-3 7M44 52l-3 7" stroke="#5fb8ff" stroke-width="3" stroke-linecap="round"/>');
  return body(CLOUD);
}

// ---------- weather ----------
function localLabel(t){
  const m=/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(t||'');if(!m)return '';
  const d=new Date(+m[1],+m[2]-1,+m[3],+m[4],+m[5]);
  return 'local '+d.toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'})+' \u00b7 '+m[4]+':'+m[5];
}
function lineChart(hours){
  if(!hours.length)return '';
  const W=900,H=130,vals=hours.map(x=>x.v),mn=Math.min(...vals),mx=Math.max(...vals),span=(mx-mn)||1;
  const pts=hours.map((x,i)=>[i*(W-40)/Math.max(1,hours.length-1)+20,H-34-((x.v-mn)/span)*(H-70)]);
  let s='<svg viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none"><defs><linearGradient id="lg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#35b6ff" stop-opacity=".35"/><stop offset="1" stop-color="#35b6ff" stop-opacity="0"/></linearGradient></defs>';
  s+='<polygon points="'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ')+' '+(W-20)+','+(H-20)+' 20,'+(H-20)+'" fill="url(#lg)"/>';
  s+='<polyline fill="none" stroke="#35b6ff" stroke-width="3" points="'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ')+'"/>';
  pts.forEach((p,i)=>{if(i%3===0)s+='<circle cx="'+p[0].toFixed(1)+'" cy="'+p[1].toFixed(1)+'" r="4" fill="#fff"/><text x="'+p[0].toFixed(1)+'" y="'+(p[1]-10).toFixed(1)+'" fill="#bfe3ff" font-size="15" text-anchor="middle">'+Math.round(hours[i].v)+'\u00b0</text>';});
  return s+'</svg>';
}
function renderWeather(p){
  stopTimers();
  const u='\u00b0';
  const stat=(k,v)=>h('div',null,h('b',{text:k}),h('span',{text:v}));
  const hrs=(p.hourly||[]);
  const labels=h('div',{class:'hrs'});
  hrs.forEach((x,i)=>{if(i%3===0){const pct=((20+i*(900-40)/Math.max(1,hrs.length-1))/900*100).toFixed(2);
    labels.appendChild(h('span',{style:'position:absolute;left:'+pct+'%;transform:translateX(-50%)',text:x.t}));}});
  const days=h('div',{class:'days'});
  (p.daily||[]).forEach((d,i)=>{days.appendChild(h('div',{class:'day'+(i===0?' today':'')},
    h('div',{text:d.day}),h('div',{html:icon(d.code,1)}),h('small',{text:'RAIN '+num(d.rain)+'%'}),
    h('div',{class:'bar'},h('i',{style:'width:'+Math.max(0,Math.min(100,d.rain||0))+'%'})),
    h('div',{text:num(d.min)+u+'  '+num(d.max)+u})));});
  const body=h('div',null,
    h('div',{class:'wx-top'},
      h('div',{class:'wx-now'},h('div',{html:icon(p.code,p.is_day)}),
        h('div',null,h('div',{class:'big',text:num(p.temp)+u}),h('div',{class:'cond',text:p.desc||''}),h('div',{class:'mut',text:'feels like '+num(p.feels)+u}))),
      h('div',{class:'stats'},stat('HUMIDITY',num(p.humidity)+'%'),stat('WIND',num(p.wind)+' '+(p.wind_unit||'')+' '+(p.wind_dir||'')),
        stat('PRESSURE',num(p.pressure)+' hPa'),stat('UV MAX',num(p.uv)),stat('SUNRISE',p.sunrise||'--'),stat('SUNSET',p.sunset||'--'))),
    h('div',{class:'chart',html:lineChart(hrs)}),labels,days);
  frame('WEATHER \u00b7 '+(p.title||''),(p.sub||'')+'  \u00b7  '+localLabel(p.local)+'  \u00b7  Open-Meteo',body);
}

// ---------- system ----------
function ringSvg(pct,color,label,txt){
  const C=2*Math.PI*44,v=Math.max(0,Math.min(100,pct||0)),off=C*(1-v/100);
  return '<svg viewBox="0 0 120 120"><circle cx="60" cy="60" r="55" fill="none" stroke="'+color+'" stroke-opacity=".35" stroke-width="3" stroke-dasharray="2 5"/>'+
   '<circle cx="60" cy="60" r="44" fill="rgba(8,30,62,.8)" stroke="rgba(255,255,255,.12)" stroke-width="9"/>'+
   '<circle cx="60" cy="60" r="44" fill="none" stroke="'+color+'" stroke-width="9" stroke-linecap="round" stroke-dasharray="'+C.toFixed(1)+'" stroke-dashoffset="'+off.toFixed(1)+'" transform="rotate(-90 60 60)"/>'+
   '<text x="60" y="63" text-anchor="middle" fill="#fff" font-size="23" font-weight="700">'+txt+'</text>'+
   '<text x="60" y="81" text-anchor="middle" fill="'+color+'" font-size="9" letter-spacing="1.5">'+label+'</text></svg>';
}
const lvl=(v,a,b)=>v>=b?'#ff4d4d':v>=a?'#ffb02e':'#35b6ff';
function histSvg(vals){
  const W=520,H=120;let s='<svg viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none" style="width:100%;height:130px">';
  [25,50,75].forEach(y=>{s+='<line x1="0" x2="'+W+'" y1="'+(H-y*H/100)+'" y2="'+(H-y*H/100)+'" stroke="rgba(53,182,255,.12)"/>';});
  if(vals.length>1){const pts=vals.map((v,i)=>[(i*W/59),H-(Math.min(100,v)*H/100)]);
    s+='<polygon points="'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ')+' '+pts[pts.length-1][0]+','+H+' 0,'+H+'" fill="rgba(53,182,255,.18)"/>';
    s+='<polyline fill="none" stroke="#35b6ff" stroke-width="2.5" points="'+pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ')+'"/>';}
  return s+'</svg>';
}
function fmtUp(s){const d=Math.floor(s/86400),hh=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return (d?d+'d ':'')+hh+'h '+m+'m';}
function renderSystem(){
  stopTimers();S.sys={hist:[],tab:'cpu',last:null};
  const gauges=h('div',{class:'gs'});
  const chart=h('div'),tabs=h('div',{class:'tabs'}),live=h('div'),alert=h('div',{class:'alert ok',text:'Scanning...'});
  const tCpu=h('span',{class:'on',text:'HISTORY \u00b7 CPU',onclick:()=>{S.sys.tab='cpu';paint();}});
  const tCores=h('span',{text:'CORES',onclick:()=>{S.sys.tab='cores';paint();}});
  tabs.appendChild(tCpu);tabs.appendChild(tCores);
  const body=h('div',null,gauges,h('div',{class:'two'},h('div',{class:'box'},tabs,chart),h('div',{class:'box'},live)),alert);
  frame('SYSTEM DIAGNOSTICS','connecting...',body);
  const subEl=S.subEl;
  function paint(){
    const p=S.sys.last;if(!p)return;
    tCpu.className=S.sys.tab==='cpu'?'on':'';tCores.className=S.sys.tab==='cores'?'on':'';
    gauges.replaceChildren(
      h('div',{class:'g'},h('div',{html:ringSvg(p.cpu,lvl(p.cpu,80,90),'CPU',num(p.cpu)+'%')}),h('small',{text:(p.ghz?p.ghz+' GHz':p.cores.length+' cores')})),
      h('div',{class:'g'},h('div',{html:ringSvg(p.ram.percent,lvl(p.ram.percent,80,90),'RAM',num(p.ram.percent)+'%')}),h('small',{text:p.ram.used_gb+' / '+p.ram.total_gb+' GB'})),
      h('div',{class:'g'},h('div',{html:ringSvg(p.gpu?p.gpu.percent:0,lvl(p.gpu?p.gpu.percent:0,80,90),'GPU',p.gpu?num(p.gpu.percent)+'%':'N/A')}),h('small',{text:p.gpu?p.gpu.name:'no GPU data'})),
      h('div',{class:'g'},h('div',{html:ringSvg(p.disk.percent,lvl(p.disk.percent,75,90),'DISK',num(p.disk.percent)+'%')}),h('small',{text:p.disk.free_gb+' GB free'})));
    if(S.sys.tab==='cpu')chart.innerHTML=histSvg(S.sys.hist);
    else{chart.innerHTML='<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px 14px;padding-top:4px">'+p.cores.map((c,i)=>'<div style="font-size:10px;color:#7fa6c4">CORE '+(i+1)+' \u00b7 '+c+'%<div class="bar" style="margin:3px 0"><i style="width:'+c+'%;display:block;height:100%;background:'+lvl(c,80,90)+'"></i></div></div>').join('')+'</div>';}
    live.replaceChildren(
      h('div',{class:'nets'},h('div',null,h('b',{text:'\u2193 DOWN'}),h('span',{text:num(p.net.down,2)+' Mb/s'})),h('div',null,h('b',{text:'\u2191 UP'}),h('span',{text:num(p.net.up,2)+' Mb/s'})),h('div',null,h('b',{text:'PROCESSES'}),h('span',{text:String(p.procs)}))),
      h('div',{class:'sec',text:'TOP PROCESSES'}),
      ...p.top.map(t=>h('div',{class:'pr'},h('span',{text:t.name}),h('div',{class:'bar'},h('i',{style:'width:'+Math.min(100,t.mb/Math.max(1,p.top[0].mb)*100)+'%'})),h('span',{text:t.mb+' MB'}))));
    const probs=p.problems||[];
    alert.className='alert'+(probs.length?'':' ok');
    alert.replaceChildren(h('b',{text:probs.length?'ATTENTION':'ALL SYSTEMS NOMINAL'}),...probs.map(x=>h('div',{text:'\u2022 '+x})));
    if(subEl)subEl.textContent=p.host+'  \u00b7  '+p.os+'  \u00b7  uptime '+fmtUp(p.uptime_s)+'  \u00b7  '+new Date().toLocaleTimeString('en-GB');
  }
  async function tick(){
    try{const p=await api('/api/system');S.sys.last=p;S.sys.hist.push(p.cpu);if(S.sys.hist.length>60)S.sys.hist.shift();paint();}catch(e){}
  }
  tick();S.timers.push(setInterval(tick,1500));
}

// ---------- news ----------
function openVideo(id,title){
  if(!/^[\w-]{11}$/.test(id||''))return;
  $('mv').pause();$('mv').removeAttribute('src');$('mv').load();$('mv').style.display='none';$('pf').style.display='block';
  $('pf').src='https://www.youtube-nocookie.com/embed/'+id+'?autoplay=1&rel=0';
  $('pyt').href='https://www.youtube.com/watch?v='+id;$('pyt').textContent='OPEN ON YOUTUBE';$('player').style.display='flex';
}
function closeMedia(){
  $('pf').src='about:blank';$('pf').style.display='block';
  const v=$('mv');try{v.pause();}catch(e){}v.removeAttribute('src');v.load();v.style.display='none';
  $('player').style.display='none';
}
function openDirectMedia(url){
  $('pf').src='about:blank';$('pf').style.display='none';
  const v=$('mv');v.style.display='block';v.src=url;v.load();
  $('pyt').href=url;$('pyt').textContent='OPEN SOURCE IN TAB';$('player').style.display='flex';
  const attempt=v.play();if(attempt&&attempt.catch)attempt.catch(()=>{});
}
function playStreamLink(raw){
  let u;try{u=new URL(String(raw||'').trim());}catch(e){throw new Error('Paste a complete HTTPS video URL.');}
  if(u.protocol!=='https:'||u.username||u.password)throw new Error('For safety, use a public HTTPS link without a username or password.');
  const host=u.hostname.toLowerCase().replace(/^www\./,'');
  const ip=/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  const privateIp=ip&&(Number(ip[1])===0||Number(ip[1])===10||Number(ip[1])===127||
    Number(ip[1])===169&&Number(ip[2])===254||Number(ip[1])===192&&Number(ip[2])===168||
    Number(ip[1])===172&&Number(ip[2])>=16&&Number(ip[2])<=31);
  if(host==='localhost'||host==='[::1]'||host.endsWith('.local')||host.endsWith('.internal')||
    host.startsWith('[fc')||host.startsWith('[fd')||host.startsWith('[fe80:')||privateIp)
    throw new Error('That link points to a private device. Use a public streaming link.');
  if(host==='youtube.com'||host==='m.youtube.com'||host==='youtube-nocookie.com'||host==='youtu.be'){
    let id=u.searchParams.get('v')||'';
    const pathMatch=/^\/(?:embed|live|shorts)\/([\w-]{11})(?:\/|$)/.exec(u.pathname);
    if(!id&&host==='youtu.be')id=u.pathname.split('/').filter(Boolean)[0]||'';
    if(!id&&pathMatch)id=pathMatch[1];
    if(/^[\w-]{11}$/.test(id)){openVideo(id);return;}
    throw new Error('Use a YouTube video link. Channel and search links can be opened from the provider cards.');
  }
  if(!/\.(?:mp4|webm|ogv|ogg|m3u8)$/i.test(u.pathname))
    throw new Error('That link is not a direct video file. Use YouTube or a direct MP4, WebM, Ogg, or HLS link.');
  openDirectMedia(u.href);
}
$('pcl').addEventListener('click',closeMedia);
function openImage(src){if(!safeUrl(src))return;$('lbi').src=src;$('lb').style.display='flex';}
$('lbc').addEventListener('click',()=>{$('lb').style.display='none';});
const NEWS_CATEGORIES=[['top','TOP STORIES'],['world','WORLD'],['africa','AFRICA'],['technology','TECH'],['business','BUSINESS'],['science','SCIENCE'],['sports','SPORTS'],['entertainment','CULTURE'],['health','HEALTH']];
async function loadNews(topic){
  const state=S.news;if(!state)return;
  const request=++state.request;
  state.status.textContent='TUNING IN · '+(topic||'TOP STORIES').toUpperCase();
  state.status.className='news-meta';
  state.categoryButtons.forEach(([key,button])=>button.className='topic'+(key===topic?' on':''));
  try{
    const data=await api('/api/news?topic='+encodeURIComponent(topic==='top'?'':topic));
    if(S.news!==state||state.request!==request)return;
    if(data.error)throw new Error(data.error);
    renderNews(data,topic);setTimeout(fit,60);setTimeout(fit,600);
  }catch(e){
    if(S.news===state&&state.request===request){state.status.textContent='FEED UNAVAILABLE · '+(e.message||'Try again shortly');state.status.className='news-meta';}
  }
}
function renderNews(d,selectedTopic){
  stopTimers();
  const priorRequest=S.news?S.news.request:0;
  const topic=selectedTopic||d.topic||'top';
  const stories=d.stories||[];
  S.news={request:priorRequest,topic:topic,cur:0,paused:false,status:h('div',{class:'news-meta'}),
    categoryButtons:[],timer:null};
  const heroBox=h('div',{class:'hero'}),list=h('div',{class:'list'});
  const count=h('span',{class:'story-count'}),progress=h('div',{class:'auto-track'},h('i'));
  const pauseButton=h('button',{class:'story-control',text:'PAUSE'});
  const search=h('input',{type:'search',maxlength:'80',placeholder:'Search headlines...','aria-label':'Search news headlines'});
  if(!NEWS_CATEGORIES.some(([key])=>key===topic)&&topic!=='top')search.value=topic;
  function showHero(i){
    if(!stories.length)return;
    S.news.cur=(i+stories.length)%stories.length;
    const s=stories[S.news.cur];if(!s)return;
    heroBox.replaceChildren(pic(s.image,s.thumb),
      h('div',{class:'cap'},h('span',{class:'tag',text:s.source}),h('h2',{text:s.title}),h('p',{text:s.summary})));
    heroBox.onclick=()=>{if(s.video)openVideo(s.video);else if(safeUrl(s.link))window.open(s.link,'_blank','noopener');};
    Array.from(list.children).forEach((c,k)=>{c.className='row'+(k===S.news.cur?' on':'');});
    count.textContent=(S.news.cur+1)+' / '+stories.length;
    progress.className='auto-track'+(S.news.paused?' paused':'');
    progress.replaceChildren(h('i'));
  }
  stories.forEach((s,i)=>{list.appendChild(h('div',{class:'row',style:'animation-delay:'+Math.min(i*45,360)+'ms',onclick:()=>{S.news.paused=true;pauseButton.textContent='PLAY';showHero(i);}},pic(s.thumb||s.image,s.image),
    h('div',null,h('b',{text:s.title}),h('small',{text:s.source.toUpperCase()+(s.video?'  \u00b7  \u25B6 VIDEO':'')}))));});
  const vids=h('div',{class:'vids'});
  (d.videos||[]).forEach(v=>{vids.appendChild(h('div',{class:'vid',onclick:()=>openVideo(v.id)},pic(v.thumb,''),h('b',{text:v.title}),h('small',{class:'mut',style:'padding:0 6px 6px;display:block',text:v.channel})));});
  const categories=h('nav',{class:'topics','aria-label':'News categories'});
  NEWS_CATEGORIES.forEach(([key,label])=>{
    const button=h('button',{type:'button',class:'topic'+(key===topic?' on':''),text:label,onclick:()=>loadNews(key)});
    S.news.categoryButtons.push([key,button]);categories.appendChild(button);
  });
  const searchForm=h('form',{class:'news-search',onsubmit:e=>{e.preventDefault();const q=search.value.trim();if(q)loadNews(q);}},
    search,h('button',{type:'submit',text:'SEARCH'}));
  const actions=h('div',{class:'news-actions'},searchForm,
    h('button',{class:'story-control',type:'button',text:'REFRESH',onclick:()=>loadNews(S.news.topic)}));
  const toolbar=h('div',{class:'news-tools'},categories,actions);
  const status=S.news.status;
  status.replaceChildren(h('span',{class:'ready',text:'FEED READY'}),h('span',{text:(stories.length+' HEADLINES · UPDATED '+new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}))}));
  const controls=h('div',{class:'story-controls'},
    h('button',{class:'story-control',type:'button',text:'PREV',onclick:()=>{S.news.paused=true;pauseButton.textContent='PLAY';showHero(S.news.cur-1);}}),
    count,progress,
    h('button',{class:'story-control',type:'button',text:'NEXT',onclick:()=>{S.news.paused=true;pauseButton.textContent='PLAY';showHero(S.news.cur+1);}}),
    pauseButton);
  pauseButton.addEventListener('click',()=>{S.news.paused=!S.news.paused;pauseButton.textContent=S.news.paused?'PLAY':'PAUSE';progress.className='auto-track'+(S.news.paused?' paused':'');});
  const body=h('div',null,toolbar,status,controls,h('div',{class:'nw'},heroBox,list),
    (d.videos&&d.videos.length)?h('div',{class:'sec',text:'VIDEOS FROM THE NEWS'}):null,(d.videos&&d.videos.length)?vids:null);
  frame('NEWS DESK \u00b7 '+(d.heading||''),'BBC \u00b7 The Guardian \u00b7 Sky News \u00b7 YouTube  \u00b7  browse feeds, search, or open a story',body);
  showHero(0);
  S.news.timer=setInterval(()=>{if(!S.news.paused&&$('player').style.display!=='flex')showHero(S.news.cur+1);},9000);
  S.timers.push(S.news.timer);
}

// ---------- watch studio ----------
const WATCH_CATEGORIES=[['featured','FEATURED'],['football','FOOTBALL'],['wrestling','WRESTLING'],['movies','MOVIES'],['live','LIVE TV']];
const WATCH_SOURCES={
  featured:[
    {name:'FIFA+',detail:'Official football live and on-demand programming. Match access varies by country.',url:'https://www.plus.fifa.com/',tag:'FOOTBALL'},
    {name:'WWE',detail:'Official WWE programming, event information, and viewing options.',url:'https://www.wwe.com/watch',tag:'WRESTLING'},
    {name:'Plex',detail:'Free movies and live channels in supported regions.',url:'https://watch.plex.tv/',tag:'MOVIES + LIVE TV'},
    {name:'YouTube Live',detail:'Browse live sports, events, and creator streams. Check the channel is official.',url:'https://www.youtube.com/live',tag:'LIVE STREAMS'}
  ],
  football:[
    {name:'FIFA+',detail:'Official FIFA live and on-demand programming. Match access varies by country.',url:'https://www.plus.fifa.com/',tag:'OFFICIAL'},
    {name:'UEFA.tv',detail:'Official UEFA video, highlights, and selected live events.',url:'https://www.uefa.tv/',tag:'OFFICIAL'},
    {name:'Search YouTube',detail:'Find official live football channels and match coverage.',url:'https://www.youtube.com/results?search_query=official+live+football+match',tag:'SEARCH'}
  ],
  wrestling:[
    {name:'WWE',detail:'Official WWE viewing options, shows, and event details.',url:'https://www.wwe.com/watch',tag:'OFFICIAL'},
    {name:'AEW',detail:'Official All Elite Wrestling home for events and viewing links.',url:'https://www.allelitewrestling.com/',tag:'OFFICIAL'},
    {name:'WWE on YouTube',detail:'Official WWE video channel. Live events may require a subscription.',url:'https://www.youtube.com/@WWE',tag:'OFFICIAL CHANNEL'}
  ],
  movies:[
    {name:'Plex',detail:'Free movies and live TV in supported regions.',url:'https://watch.plex.tv/',tag:'FREE · REGION DEPENDENT'},
    {name:'Tubi',detail:'Free, ad-supported films and shows where the service is available.',url:'https://tubitv.com/',tag:'FREE · REGION DEPENDENT'},
    {name:'Pluto TV',detail:'Free, ad-supported movies and live channels in supported regions.',url:'https://pluto.tv/',tag:'FREE · REGION DEPENDENT'}
  ],
  live:[
    {name:'YouTube Live',detail:'Browse live sports, events, news, and creator streams.',url:'https://www.youtube.com/live',tag:'LIVE'},
    {name:'Plex Live TV',detail:'Free live channels where available.',url:'https://watch.plex.tv/live-tv',tag:'FREE · REGION DEPENDENT'},
    {name:'Pluto TV',detail:'Free live channels and on-demand viewing where available.',url:'https://pluto.tv/live-tv',tag:'FREE · REGION DEPENDENT'}
  ]
};
function renderWatch(d){
  stopTimers();
  const query=String(d.query||'').trim();
  const initial=/wrestl|wwe|aew/i.test(query)?'wrestling':/movie|film|cinema/i.test(query)?'movies':/live|stream|tv/i.test(query)?'live':/football|soccer|match|fifa|uefa/i.test(query)?'football':'featured';
  const categories=h('nav',{class:'watch-cats','aria-label':'Streaming categories'}),grid=h('div',{class:'watch-grid'});
  const searchInput=h('input',{type:'search',maxlength:'100',placeholder:'Search a match, event, show, or movie...','aria-label':'Search videos'});
  const playInput=h('input',{type:'url',maxlength:'500',placeholder:'Paste a YouTube or direct HTTPS video link...','aria-label':'Video stream URL'});
  const searchHint=h('div',{class:'watch-hint'}),playHint=h('div',{class:'watch-hint'});
  const searchForm=h('form',{class:'watch-form',onsubmit:e=>{
    e.preventDefault();const q=searchInput.value.trim();
    if(!q){searchHint.className='watch-hint err';searchHint.textContent='Enter a title, match, or event to search.';searchInput.focus();return;}
    const suffix={football:' official live match',wrestling:' official full match',movies:' official movie',live:' official live stream',featured:' official'}[state.category]||' official';
    window.open('https://www.youtube.com/results?search_query='+encodeURIComponent(q+suffix),'_blank','noopener,noreferrer');
    searchHint.className='watch-hint';searchHint.textContent='YouTube search opened in a new tab.';
  }},searchInput,h('button',{type:'submit',text:'SEARCH VIDEOS'}));
  const playForm=h('form',{class:'watch-form',onsubmit:e=>{
    e.preventDefault();try{playStreamLink(playInput.value);playHint.className='watch-hint';playHint.textContent='Opening video...';}
    catch(err){playHint.className='watch-hint err';playHint.textContent=err.message||'That video link could not be opened.';}
  }},playInput,h('button',{type:'submit',text:'PLAY HERE'}));
  const state={category:initial};
  if(query)searchInput.value=query;
  function paint(){
    categories.replaceChildren(...WATCH_CATEGORIES.map(([key,label])=>h('button',{type:'button',class:'watch-cat'+(key===state.category?' on':''),text:label,onclick:()=>{state.category=key;paint();}})));
    grid.replaceChildren(...(WATCH_SOURCES[state.category]||WATCH_SOURCES.featured).map((item,i)=>
      h('a',{class:'watch-card',href:item.url,target:'_blank',rel:'noopener noreferrer',style:'animation-delay:'+Math.min(i*65,260)+'ms'},
        h('b',{text:item.name}),h('small',{text:item.detail}),h('em',{text:item.tag+'  ·  OPEN OFFICIAL SOURCE'}))));
  }
  const intro=h('div',{class:'watch-intro'},h('div',null,
    h('b',{text:'SPORTS · WRESTLING · FILMS · LIVE CHANNELS'}),
    h('small',{text:'Choose an official service, search video listings, or paste a playable video URL. Live rights and subscriptions vary by country.'})),
    h('div',{class:'watch-pulse',text:'▶','aria-hidden':'true'}));
  const tools=h('div',{class:'watch-tools'},
    h('section',{class:'watch-tool'},h('h2',{text:'FIND SOMETHING TO WATCH'}),
      h('p',{text:'Search YouTube listings for official channels, match coverage, wrestling clips, trailers, and free films.'}),searchForm,searchHint),
    h('section',{class:'watch-tool'},h('h2',{text:'PLAY A VIDEO LINK'}),
      h('p',{text:'YouTube videos and direct HTTPS MP4, WebM, Ogg, or HLS links can open here when your browser supports them. Protected services open on their official site.'}),playForm,playHint));
  frame('WATCH STUDIO','OFFICIAL STREAMING DESTINATIONS  ·  VIDEO SEARCH  ·  PERSONAL STREAM LINKS',
    h('div',null,intro,categories,grid,tools),'watch-panel');
  paint();
}

// ---------- info ----------
function renderInfo(d){
  stopTimers();
  const imgs=d.images||[];
  const heroBox=h('div',{class:'hero'});
  if(imgs[0]){heroBox.appendChild(pic(imgs[0].src,''));heroBox.onclick=()=>openImage(imgs[0].src);}
  const gal=h('div',{class:'gal'});
  imgs.slice(1,9).forEach(i=>{const im=pic(i.src,'');im.title=i.caption||'';im.addEventListener('click',()=>openImage(i.src));gal.appendChild(im);});
  const right=h('div',null,h('div',{class:'mut',text:(d.desc||'').toUpperCase()}),h('p',{class:'ext',text:d.extract||''}),
    safeUrl(d.page)?h('a',{class:'btn',href:d.page,target:'_blank',rel:'noopener noreferrer',text:'READ MORE \u00b7 WIKIPEDIA'}):null,
    safeUrl(d.videos)?h('a',{class:'btn',href:d.videos,target:'_blank',rel:'noopener noreferrer',text:'WATCH VIDEOS'}):null);
  frame((d.title||'').toUpperCase(),'Wikipedia  \u00b7  click a picture to enlarge',
    h('div',null,h('div',{class:'info'},imgs[0]?heroBox:h('div'),right),imgs.length>1?h('div',{class:'sec',text:'GALLERY'}):null,imgs.length>1?gal:null));
}

// ---------- disk ----------
function fmtSize(b){b=+b||0;if(b>=1073741824)return (b/1073741824).toFixed(b>=10737418240?0:1)+' GB';if(b>=1048576)return Math.round(b/1048576)+' MB';return Math.round(b/1024)+' KB';}
function renderDisk(){
  stopTimers();S.disk={stack:[],last:null,done:false};
  const gaugeBox=h('div',{class:'g'}),strip=h('div',{class:'strip'}),legend=h('div',{class:'mut',style:'font-size:11px;margin-top:8px;line-height:1.6'});
  const crumb=h('div',{class:'crumb'}),bars=h('div'),big=h('div'),clean=h('div'),advice=h('div',{class:'adv'});
  const box=(t,...k)=>h('div',{class:'box',style:'min-height:0;margin-bottom:14px'},h('div',{class:'sec',style:'margin-top:0',text:t}),...k);
  const body=h('div',null,
    h('div',{class:'dtop'},gaugeBox,h('div',null,h('div',{class:'sec',style:'margin-top:0',text:'DISK LAYOUT'}),strip,legend)),
    h('div',{class:'two',style:'margin-bottom:14px'},box('WHAT IS USING SPACE',crumb,bars),box('BIGGEST FILES',big)),
    box('FREE UP SPACE  \u00b7  nothing is deleted for you',clean),box('PARTITIONS',advice));
  frame('DISK ANALYSIS','starting...',body);
  const subEl=S.subEl;
  function paintBars(){
    const d=S.disk.last,st=S.disk.stack;if(!d)return;
    const cur=st.length?st[st.length-1].kids:(d.tops||[]);
    const mx=Math.max(1,...cur.map(k=>k.size));
    crumb.replaceChildren(...[h('span',{text:(d.drive||'')+st.map(s=>'  \u203a  '+s.name).join('')}),
      st.length?h('a',{text:'\u2190 BACK',onclick:()=>{st.pop();paintBars();}}):null].filter(Boolean));
    bars.replaceChildren(...(cur.length?cur.map(k=>{
      const props={class:'drow'+(k.dir?'':' file')};
      if(k.dir)props.onclick=()=>drill(k);
      return h('div',props,h('span',{text:k.name}),h('div',{class:'bar',style:'margin:0'},h('i',{style:'width:'+Math.max(2,k.size/mx*100)+'%'})),h('span',{text:fmtSize(k.size)}));
    }):[h('div',{class:'mut',text:d.state==='done'?'Nothing big in here.':'scanning...'})]));
  }
  async function drill(k){
    try{const r=await api('/api/disk/children?path='+encodeURIComponent(k.path));S.disk.stack.push({name:k.name,kids:r.kids||[]});paintBars();}catch(e){}
  }
  function paint(d){
    S.disk.last=d;
    if(d.state==='idle'){subEl.textContent='no scan yet';return;}
    if(d.state==='error'){subEl.textContent='scan failed';advice.replaceChildren(h('p',{text:d.error||'The scan failed.'}));stopTimers();return;}
    const u=d.usage||{percent:0,free:0};
    subEl.textContent=(d.state==='done'?'scan complete in '+Math.round(d.elapsed||0)+' s'+(d.partial?' (partial - time limit reached)':''):'scanning '+(d.drive||'')+'  \u00b7  '+Number(d.files||0).toLocaleString()+' files  \u00b7  '+fmtSize(d.bytes)+' counted')+'  \u00b7  read-only';
    gaugeBox.replaceChildren(h('div',{html:ringSvg(u.percent,lvl(u.percent,75,90),'DISK '+(d.drive||''),Math.round(u.percent)+'%')}),h('small',{text:fmtSize(u.free)+' free of '+fmtSize(u.total)}));
    const segs=(d.layout&&d.layout.segments)||(d.volumes||[]).map(v=>({label:v.letter+':',kind:'data',size:v.total,target:(v.letter+':')===d.drive,free:v.free}));
    const total=segs.reduce((a,s)=>a+s.size,0)||1;
    strip.replaceChildren(...segs.map(s=>h('div',{class:'seg '+s.kind+(s.target?' target':''),style:'flex:'+Math.max(s.size,total*0.05)+' 1 0',title:s.label+' '+fmtSize(s.size),text:s.label+'  '+fmtSize(s.size)})));
    legend.replaceChildren(...(d.volumes||[]).map(v=>h('div',{text:v.letter+':  '+fmtSize(v.total)+'  \u00b7  '+fmtSize(v.free)+' free  \u00b7  '+Math.round(v.percent)+'% used'})));
    paintBars();
    big.replaceChildren(...((d.big&&d.big.length)?d.big.map(b=>h('div',{class:'drow file',style:'grid-template-columns:1fr 64px'},h('span',{title:b.path,text:b.name}),h('span',{text:fmtSize(b.size)}))):[h('div',{class:'mut',text:d.state==='done'?'No files over 100 MB.':'scanning...'})]));
    clean.replaceChildren(...((d.clean&&d.clean.length)?d.clean.map(c=>h('div',{class:'cl'},h('div',null,h('b',{text:c.label}),h('span',{class:'tg '+c.kind,text:c.kind==='safe'?'SAFE':c.kind==='review'?'REVIEW':'INFO'})),h('b',{text:fmtSize(c.size)}),h('small',{text:c.how}))):[h('div',{class:'mut',text:d.state==='done'?'Nothing large found in the usual places.':'scanning...'})]));
    advice.replaceChildren(...((d.advice&&d.advice.length)?d.advice.map(a=>h('p',{text:a})):[h('p',{class:'mut',text:'Working it out...'})]));
    if(d.state==='done'&&!S.disk.done){S.disk.done=true;stopTimers();setTimeout(fit,60);}
  }
  async function tick(){try{paint(await api('/api/disk'));}catch(e){}}
  tick();S.timers.push(setInterval(tick,1000));
}

// ---------- commands ----------
function exec(c){
  if(c.cmd==='loading')renderLoading(c.label);
  else if(c.cmd==='error')renderError(c.msg);
  else if(c.cmd==='show'){
    const f={weather:renderWeather,system:renderSystem,news:renderNews,info:renderInfo,disk:renderDisk,watch:renderWatch}[c.panel];
    if(f){f(c.data||{});setTimeout(fit,60);setTimeout(fit,600);}
  }
}
async function poll(){try{const j=await api('/poll');(j.commands||[]).forEach(exec);}catch(e){}}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeMedia();$('lb').style.display='none';}});
renderIdle();setInterval(poll,500);poll();
window.__panels={renderWeather,renderSystem,renderNews,renderInfo,renderDisk,renderWatch,exec,icon};
})();
</script></body></html>
"""
