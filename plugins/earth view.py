"""
earth_view.py - Jarvis plugin: a voice-controlled interactive 3D Earth.

Say "show me the Earth", "go to London", "where am I", "street map", "show cameras",
"show flights", "where is the ISS" ... and Self opens a window with a 3D globe that obeys.
Layers (all free, no API keys):
    * holographic globe  /  Blue Marble satellite Earth with near-live cloud cover
       /  street map, zooming down to streets
    * "where am I": your real position (Windows location - Wi-Fi/GPS - with the internet
      connection as a rough fallback), shown as a pin with the accuracy circle
    * going to a place switches to satellite imagery and marks its cities, districts,
      stations and landmarks (OpenStreetMap)
    * live public traffic cameras (CCTV) where a city publishes them: London (TfL JamCam)
      and New York (NYC DOT), plus any cameras you list in  self_webcams.json
    * live aircraft as small plane icons, satellites and the ISS, 24 h of earthquakes,
      weather for the spot you are looking at

Your own cameras: put a file  self_webcams.json  next to this plugin, for example
    [{"name": "Harbour cam", "lat": 51.5, "lng": -0.12,
      "image": "https://example.com/cam.jpg"},
     {"name": "Square (live)", "lat": 48.85, "lng": 2.35,
      "embed": "https://www.youtube-nocookie.com/embed/VIDEO_ID?autoplay=1&mute=1"}]
"image" is a picture that refreshes, "video" a short mp4 clip, "embed" a page that may be
shown in a frame (for example a YouTube live stream).

How it works: the plugin starts a tiny web server that only listens on this PC (127.0.0.1)
and opens the globe page in an app-style Edge/Chrome window. Voice commands become small
messages the page picks up. The server also fetches the live data for the page.

Install: copy into the  plugins  folder and restart Jarvis. No pip installs.
The page loads its 3D libraries from the internet (jsDelivr) each time.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import difflib
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --------------------------------------------------------------------------
# Upstream data sources (all keyless). Fixed templates only: the page cannot
# make this server fetch an arbitrary address.
# --------------------------------------------------------------------------
UP = {
    "flights_a": "https://api.airplanes.live/v2/point/{lat:.3f}/{lon:.3f}/{nm}",
    "flights_b": "https://api.adsb.lol/v2/point/{lat:.3f}/{lon:.3f}/{nm}",
    "geocode": "https://geocoding-api.open-meteo.com/v1/search?name={q}&count=10&language=en&format=json",
    "nominatim": "https://nominatim.openstreetmap.org/search?q={q}&format=jsonv2&limit=6&accept-language=en",
    "reverse": "https://api.bigdatacloud.net/data/reverse-geocode-client?latitude={lat:.4f}&longitude={lon:.4f}&localityLanguage=en",
    "weather": "https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
               "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code&timezone=auto",
    "tle": "https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=tle",
    "quakes": "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_day.geojson",
    "ip_a": "https://ipwho.is/",
    "ip_b": "https://get.geojs.io/v1/ip/geo.json",
    "tfl": "https://api.tfl.gov.uk/Place/Type/JamCam",
    "nyc": "https://webcams.nyctmc.org/api/cams",
    "wiki": "https://en.wikipedia.org/w/api.php?action=query&list=geosearch&gscoord={lat:.5f}%7C{lon:.5f}"
            "&gsradius={r}&gslimit=60&format=json",
    "windy": "https://api.windy.com/webcams/api/v3/webcams?nearby={lat:.4f},{lon:.4f},{km}&limit=24"
             "&include=location,images,player",
    "mapillary": "https://graph.mapillary.com/images?access_token={token}"
                 "&fields=id,geometry,thumb_1024_url,captured_at&bbox={w:.5f},{s:.5f},{e:.5f},{n:.5f}&limit=40",
}
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.private.coffee/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
TLE_GROUPS = ("stations", "visual")
CACHE_SECONDS = {"tle": 6 * 3600, "quakes": 300, "weather": 300, "reverse": 600, "geocode": 3600,
                 "places": 600, "cams": 600, "wcams": 240, "mly": 600}
ALIVE_SECONDS = 6.0     # the page counts as open if it polled this recently
WAIT_SECONDS = 7.0      # how long run() waits for slow work so Self can say the result

_lock = threading.Lock()
_server = None
_port = 0
_token = ""
_cmds: list[dict] = []
_last_poll = 0.0
_state: dict = {}
_me: dict = {}
_proc = None
_cache: dict = {}


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
def _fetch(url: str, timeout: float = 12.0, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "JARVIS-Self-Earth/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _post(url: str, form: dict, timeout: float = 25.0) -> bytes:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode("utf-8"),
                                 headers={"User-Agent": "JARVIS-Self-Earth/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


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


def _safe_url(u) -> str:
    u = str(u or "").strip()
    return u if re.match(r"^https?://", u, re.I) else ""


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def _view_altitude(kind: str, pop) -> float:
    """How high to fly (globe radii) so the place fills the screen. 0.01 is about 64 km up."""
    kind = str(kind or "")
    try:
        pop = int(pop or 0)
    except (TypeError, ValueError):
        pop = 0
    if kind.startswith("PCL"):
        return 0.6                      # a whole country
    if kind in ("ADM1", "ADM2"):
        return 0.15
    if kind.startswith("PPL"):
        if kind in ("PPLC", "PPLA") or pop >= 1_000_000:
            return 0.009                # a big city: the whole city in view
        if pop >= 100_000:
            return 0.006
        return 0.003
    return 0.002                        # a landmark or building


def _norm(x) -> str:
    t = unicodedata.normalize("NFKD", str(x or "").lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", t)


def _geo_class(q: str, name) -> int:
    """2 = same name, 1 = one name contains the other, 0 = only a loose match."""
    n = _norm(name)
    if n == q:
        return 2
    if len(q) >= 4 and len(n) >= 4 and (q in n or n in q):
        return 1
    return 0


def _nominatim(place: str):
    """OpenStreetMap's own search: much better at local place names (and alternate spellings)."""
    rows = json.loads(_fetch(UP["nominatim"].format(q=urllib.parse.quote(place)), timeout=10))
    pick = next((r for r in rows if (r.get("category") or r.get("class")) in ("place", "boundary")),
                rows[0] if rows else None)
    if not pick:
        return None
    lat, lng = float(pick["lat"]), float(pick["lon"])
    try:
        s_, n_, w_, e_ = (float(v) for v in pick["boundingbox"])
        span = max(_km(s_, w_, n_, w_), _km(s_, w_, s_, e_))
    except Exception:  # noqa: BLE001 - no box: treat as a town
        span = 15.0
    parts = [x.strip() for x in str(pick.get("display_name") or place).split(",") if x.strip()]
    name = ", ".join(dict.fromkeys([parts[0]] + parts[-3:-1] + parts[-1:])) if len(parts) > 3 else ", ".join(parts)
    return {"name": name, "lat": lat, "lng": lng, "alt": max(0.002, min(0.6, span / 6371.0 * 3))}


def _geocode(place: str):
    def make():
        q = _norm(place.split(",")[0])
        res, err = [], None
        try:
            res = json.loads(_fetch(UP["geocode"].format(q=urllib.parse.quote(place)))).get("results") or []
        except Exception as e:  # noqa: BLE001 - try the other service
            err = e

        def rank(r):
            c = _geo_class(q, r.get("name"))
            ratio = difflib.SequenceMatcher(None, q, _norm(r.get("name"))).ratio()
            return (c, int(r.get("population") or 0) if c else 0, ratio)
        best = max(res, key=rank) if res else None
        if best is None or _geo_class(q, best.get("name")) == 0:
            try:                                   # no real name match: ask OpenStreetMap
                hit = _nominatim(place)
                if hit:
                    return hit
            except Exception as e:  # noqa: BLE001
                err = err or e
            best = res[0] if res else None
        if best is None:
            if err is not None and not res:
                raise err
            return None
        name = ", ".join(x for x in (best.get("name"), best.get("admin1"), best.get("country")) if x)
        return {"name": name, "lat": float(best["latitude"]), "lng": float(best["longitude"]),
                "alt": _view_altitude(best.get("feature_code"), best.get("population"))}
    return _cached("geocode", place.lower().strip(), make)


def _reverse(lat: float, lon: float) -> str:
    key = f"{round(lat, 1)},{round(lon, 1)}"
    data = _cached("reverse", key, lambda: json.loads(_fetch(UP["reverse"].format(lat=lat, lon=lon))))
    return ", ".join(x for x in (data.get("locality") or data.get("city"),
                                 data.get("principalSubdivision"), data.get("countryName")) if x)


def _flights(lat: float, lon: float, nm: int) -> dict:
    last = None
    for key in ("flights_a", "flights_b"):
        try:
            data = json.loads(_fetch(UP[key].format(lat=lat, lon=lon, nm=nm)))
            out = []
            for a in (data.get("ac") or data.get("aircraft") or [])[:400]:
                la, lo = a.get("lat"), a.get("lon")
                if la is None or lo is None:
                    continue
                alt = a.get("alt_baro")
                if alt == "ground" or not isinstance(alt, (int, float)):
                    alt = 0
                out.append({"id": str(a.get("hex") or ""),
                            "call": str(a.get("flight") or a.get("r") or "").strip(),
                            "lat": la, "lng": lo, "alt_ft": alt,
                            "spd": a.get("gs"), "hdg": a.get("track"),
                            "type": str(a.get("t") or "")})
            return {"aircraft": out}
        except Exception as e:  # noqa: BLE001 - try the next feed
            last = e
    raise RuntimeError(f"no flight feed answered ({type(last).__name__})")


# --------------------------------------------------------------------------
# Where am I
# --------------------------------------------------------------------------
_PS_WINRT = r"""
$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  [void][Windows.Devices.Geolocation.Geolocator, Windows.Devices.Geolocation, ContentType = WindowsRuntime]
  [void][Windows.Devices.Geolocation.Geoposition, Windows.Devices.Geolocation, ContentType = WindowsRuntime]
  $m = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
         $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
         $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
  $gl = New-Object Windows.Devices.Geolocation.Geolocator
  $gl.DesiredAccuracy = [Windows.Devices.Geolocation.PositionAccuracy]::High
  $t = $m.MakeGenericMethod([Windows.Devices.Geolocation.Geoposition]).Invoke($null, @($gl.GetGeopositionAsync()))
  if (-not $t.Wait(20000)) { 'unknown' } else {
    $c = $t.Result.Coordinate
    [string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0},{1},{2}',
      $c.Point.Position.Latitude, $c.Point.Position.Longitude, $c.Accuracy) }
} catch { 'error:' + $_.Exception.Message }
"""

_PS_LOCATION = r"""
Add-Type -AssemblyName System.Device
$w = New-Object System.Device.Location.GeoCoordinateWatcher([System.Device.Location.GeoPositionAccuracy]::High)
[void]$w.TryStart($false, [TimeSpan]::FromSeconds(8))
$l = $w.Position.Location
if ($l.IsUnknown) { 'unknown' } else {
  [string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0},{1},{2}', $l.Latitude, $l.Longitude, $l.HorizontalAccuracy) }
"""

_loc_note = ""          # why the precise fix failed (spoken when only the rough one is available)


def _run_ps(script: str, timeout: float) -> str:
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", script],
                       capture_output=True, text=True, timeout=timeout, creationflags=0x08000000)
    lines = (r.stdout or "").strip().splitlines()
    return lines[-1].strip() if lines else ""


def _windows_location():
    """The position Windows itself knows (Wi-Fi / GPS). Needs Settings > Privacy > Location on,
    including 'Let desktop apps access your location'."""
    global _loc_note
    if os.name != "nt":
        return None
    _loc_note = "Windows couldn't find a position. Is Location switched on, and is the PC on Wi-Fi?"
    for script, tmo in ((_PS_WINRT, 35), (_PS_LOCATION, 25)):
        try:
            out = _run_ps(script, tmo)
        except Exception:  # noqa: BLE001 - no PowerShell / timed out
            continue
        if out.startswith("error:"):
            low = out.lower()
            if "denied" in low or "access" in low:
                _loc_note = ("Windows is blocking location for desktop apps. In Settings, Privacy and "
                             "security, Location: turn on Location services and 'Let desktop apps "
                             "access your location'.")
            continue
        try:
            lat, lng, acc = (float(x) for x in out.split(",")[:3])
        except ValueError:
            continue
        if (not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0)
                or math.isnan(lat) or math.isnan(lng)):
            continue
        if math.isnan(acc):
            acc = 100.0
        return {"lat": lat, "lng": lng, "acc": max(5.0, acc), "src": "Windows location"}
    return None


def _saved_location():
    """Optional preferred location in self_location.json, used before device/IP estimates."""
    try:
        d = json.loads(Path(__file__).with_name("self_location.json").read_text(encoding="utf-8"))
        lat, lng = float(d["lat"]), float(d.get("lng", d.get("lon")))
        acc = float(d.get("acc", 30))
    except Exception:  # noqa: BLE001 - no file / bad file
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return {"lat": lat, "lng": lng, "acc": max(5.0, acc), "src": "your saved location"}


def _ip_location():
    """City-level only: where the internet connection appears to be."""
    for key in ("ip_a", "ip_b"):
        try:
            d = json.loads(_fetch(UP[key], timeout=8))
            lat, lng = float(d.get("latitude")), float(d.get("longitude"))
            if d.get("success") is False or not (-90 <= lat <= 90 and -180 <= lng <= 180):
                continue
            return {"lat": lat, "lng": lng, "acc": 5000.0, "src": "your internet connection"}
        except Exception:  # noqa: BLE001 - next service
            continue
    return None


def _locate() -> dict:
    saved = _saved_location()
    if saved:
        return saved
    win = _windows_location()
    if win and win["acc"] <= 3000:
        return win
    ip = _ip_location()
    if ip and win:
        return win if win["acc"] <= ip["acc"] else ip
    fix = ip or win
    if not fix:
        raise LookupError("I couldn't work out where you are. Check the internet connection. "
                          + (_loc_note or "Also check that Location is on in Windows Settings."))
    return fix


# --------------------------------------------------------------------------
# Places (cities, districts, stations, landmarks) from OpenStreetMap
# --------------------------------------------------------------------------
_PLACE_PRI = {"city": 6, "town": 5, "aerodrome": 5, "suburb": 4, "attraction": 4, "station": 3,
              "village": 3, "neighbourhood": 2, "quarter": 2}


def _parse_overpass(raw: dict, lat: float, lon: float) -> list[dict]:
    seen, out = set(), []
    for el in raw.get("elements") or []:
        tags = el.get("tags") or {}
        name = str(tags.get("name") or "").strip()
        la, lo = el.get("lat"), el.get("lon")
        if not name or la is None or lo is None:
            continue
        kind = (tags.get("place") if tags.get("place") else
                "aerodrome" if tags.get("aeroway") else
                "attraction" if tags.get("tourism") else "station")
        k = (name.lower(), kind)
        if k in seen:
            continue
        seen.add(k)
        out.append({"name": name[:60], "kind": kind, "lat": la, "lng": lo,
                    "pri": _PLACE_PRI.get(kind, 1), "d": _km(lat, lon, la, lo)})
    return out


def _wiki_places(lat: float, lon: float, r: int) -> list[dict]:
    """Backup source (Wikipedia geosearch, 10 km max): notable places near a point."""
    r = max(100, min(10000, int(r)))
    data = json.loads(_fetch(UP["wiki"].format(lat=lat, lon=lon, r=r), timeout=10))
    out = []
    for it in (data.get("query") or {}).get("geosearch") or []:
        la, lo, name = it.get("lat"), it.get("lon"), str(it.get("title") or "").strip()
        if la is None or lo is None or not name:
            continue
        out.append({"name": name[:60], "kind": "attraction", "lat": la, "lng": lo,
                    "pri": 3, "d": _km(lat, lon, la, lo)})
    return out


def _places(lat: float, lon: float, r: int) -> list[dict]:
    r = int(r)
    tier = 2 if r > 40000 else 1 if r > 12000 else 0    # zoomed out: fewer kinds of place (a full query times out)
    big = tier == 2
    key = f"{round(lat, 2)},{round(lon, 2)},{r // 2000},{tier}"

    def make():
        a = f"(around:{r},{lat:.5f},{lon:.5f})"
        if big:
            body = (f'node["place"~"^(city|town)$"]["name"]{a};'
                    f'node["aeroway"="aerodrome"]["name"]["iata"]{a};')
        elif tier == 1:
            body = f'node["place"~"^(city|town|village|suburb)$"]["name"]{a};'
        else:
            body = (f'node["place"~"^(city|town|village|suburb|neighbourhood|quarter)$"]["name"]{a};'
                    f'node["railway"="station"]["name"]{a};'
                    f'node["public_transport"="station"]["name"]{a};'
                    f'node["tourism"="attraction"]["name"]{a};'
                    f'node["aeroway"="aerodrome"]["name"](around:{r * 2},{lat:.5f},{lon:.5f});')
        q = f"[out:json][timeout:25];({body});out 260;"
        raw, last, werr = None, None, None
        for url in OVERPASS:
            try:
                raw = json.loads(_post(url, {"data": q}, timeout=20))
                break
            except Exception as e:  # noqa: BLE001 - try the next mirror
                last = e
        out = _parse_overpass(raw, lat, lon) if raw is not None else []
        if not out and not big:
            try:                                        # backup source
                out = _wiki_places(lat, lon, r)
            except Exception as e:  # noqa: BLE001
                werr = e
        if raw is None and not out:
            raise RuntimeError(f"no map service answered ({type(last).__name__}: {last}; backup: "
                               f"{type(werr).__name__ if werr else 'nothing found'})")
        out.sort(key=lambda p: (-p["pri"], p["d"]))
        for p in out:
            p.pop("d", None)
        return out[:150]
    return _cached("places", key, make)


# --------------------------------------------------------------------------
# Live public cameras (CCTV)
# --------------------------------------------------------------------------
def _tfl_all() -> list[dict]:
    def make():
        url = UP["tfl"]
        if os.environ.get("TFL_APP_KEY"):
            url += "?app_key=" + urllib.parse.quote(os.environ["TFL_APP_KEY"])
        data = json.loads(_fetch(url, timeout=25))
        out = []
        for it in data if isinstance(data, list) else []:
            props = {p.get("key"): p.get("value") for p in (it.get("additionalProperties") or [])
                     if isinstance(p, dict)}
            img = _safe_url(props.get("imageUrl"))
            lat, lon = it.get("lat"), it.get("lon")
            if not img or lat is None or lon is None:
                continue
            if str(props.get("available", "true")).lower() == "false":
                continue
            out.append({"id": "tfl" + str(it.get("id") or len(out)), "name": str(it.get("commonName") or "Camera")[:80],
                        "lat": float(lat), "lng": float(lon), "image": img,
                        "video": _safe_url(props.get("videoUrl"))})
        return out
    return _cached("cams", "tfl", make)


def _nyc_all() -> list[dict]:
    def make():
        data = json.loads(_fetch(UP["nyc"], timeout=25))
        rows = data if isinstance(data, list) else (data.get("cameras") or data.get("data") or [])
        out = []
        for it in rows:
            if not isinstance(it, dict):
                continue
            lat = it.get("latitude", it.get("lat"))
            lon = it.get("longitude", it.get("lng", it.get("lon")))
            cid = it.get("id") or it.get("cameraId")
            img = _safe_url(it.get("imageUrl") or it.get("image") or it.get("url"))
            if not img and cid:
                img = f"https://webcams.nyctmc.org/api/cams/{urllib.parse.quote(str(cid))}/image"
            if lat is None or lon is None or not img or it.get("isOnline") is False:
                continue
            out.append({"id": "nyc" + str(cid or len(out)), "name": str(it.get("name") or "Camera")[:80],
                        "lat": float(lat), "lng": float(lon), "image": img, "video": ""})
        return out
    return _cached("cams", "nyc", make)


def _custom_cams() -> list[dict]:
    path = Path(__file__).with_name("self_webcams.json")
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - no file, or not valid JSON
        return []
    out = []
    for i, it in enumerate(rows if isinstance(rows, list) else []):
        try:
            cam = {"id": f"own{i}", "name": str(it.get("name") or "My camera")[:80],
                   "lat": float(it["lat"]), "lng": float(it.get("lng", it.get("lon"))),
                   "image": _safe_url(it.get("image")), "video": _safe_url(it.get("video")),
                   "embed": _safe_url(it.get("embed"))}
        except Exception:  # noqa: BLE001 - skip a bad entry
            continue
        if cam["image"] or cam["video"] or cam["embed"]:
            out.append(cam)
    return out


def _key(name: str) -> str:
    """An optional free API key: environment variable, or self_keys.json next to this plugin."""
    v = os.environ.get(name, "").strip()
    if v:
        return v
    try:
        d = json.loads(Path(__file__).with_name("self_keys.json").read_text(encoding="utf-8"))
        return str(d.get(name) or "").strip()
    except Exception:  # noqa: BLE001 - no file
        return ""


def _windy_cams(lat: float, lon: float) -> list[dict]:
    """Real live webcams worldwide (needs a free key from api.windy.com/keys)."""
    key = _key("WINDY_API_KEY")
    if not key:
        return []

    def make():
        url = UP["windy"].format(lat=lat, lon=lon, km=100)
        data = json.loads(_fetch(url, timeout=20, headers={"x-windy-api-key": key}))
        out = []
        for w in data.get("webcams") or []:
            loc = w.get("location") or {}
            la, lo = loc.get("latitude"), loc.get("longitude")
            if la is None or lo is None:
                continue
            cur = (w.get("images") or {}).get("current") or {}
            image = _safe_url(cur.get("preview") or cur.get("thumbnail"))
            live = (w.get("player") or {}).get("live")
            embed = _safe_url(live if isinstance(live, str) else "")
            if not (image or embed):
                continue
            out.append({"id": "wdy" + str(w.get("webcamId")), "name": str(w.get("title") or "Webcam")[:80],
                        "lat": float(la), "lng": float(lo), "image": image, "video": "", "embed": embed,
                        "static": True, "km": round(_km(lat, lon, float(la), float(lo)), 1)})
        out.sort(key=lambda c: c["km"])
        return out
    return _cached("wcams", f"{round(lat, 1)},{round(lon, 1)}", make)


def _mapillary_photos(lat: float, lon: float) -> list[dict]:
    """Street-level photos (not live) from Mapillary (needs a free token from mapillary.com/developer)."""
    token = _key("MAPILLARY_TOKEN")
    if not token:
        return []

    def make():
        d = 0.03
        url = UP["mapillary"].format(token=urllib.parse.quote(token), w=lon - d, s=lat - d,
                                     e=lon + d, n=lat + d)
        data = json.loads(_fetch(url, timeout=20))
        out = []
        for it in data.get("data") or []:
            c = (it.get("geometry") or {}).get("coordinates") or []
            img = _safe_url(it.get("thumb_1024_url"))
            if len(c) < 2 or not img:
                continue
            when = ""
            try:
                when = " " + time.strftime("%Y-%m", time.gmtime(int(it["captured_at"]) / 1000))
            except Exception:  # noqa: BLE001
                pass
            out.append({"id": "mly" + str(it.get("id")), "name": "Street photo" + when,
                        "lat": float(c[1]), "lng": float(c[0]), "image": img, "video": "", "embed": "",
                        "static": True, "still": True, "km": round(_km(lat, lon, float(c[1]), float(c[0])), 2)})
        out.sort(key=lambda c: c["km"])
        return out[:20]
    return _cached("mly", f"{round(lat, 3)},{round(lon, 3)}", make)


def _cams(lat: float, lon: float, radius_km: float = 8.0, n: int = 40) -> dict:
    """Cameras near a point. {"provider": name or "", "cams": [...], "note": "", "needs_key": bool}."""
    cams, names, note = [], [], ""
    own = _custom_cams()
    if own:
        names.append("your list")
        cams += own
    try:
        if 51.2 <= lat <= 51.75 and -0.6 <= lon <= 0.35:
            names.append("TfL JamCam")
            cams += _tfl_all()
        elif 40.45 <= lat <= 40.95 and -74.3 <= lon <= -73.65:
            names.append("NYC DOT")
            cams += _nyc_all()
    except Exception as e:  # noqa: BLE001 - the city feed is down
        note = f"the camera service didn't answer ({type(e).__name__})"
    near = sorted(((_km(lat, lon, c["lat"], c["lng"]), c) for c in cams), key=lambda t: t[0])
    picked = [dict(c, km=round(d, 2)) for d, c in near if d <= radius_km][:n]
    for fn, label in ((_windy_cams, "Windy Webcams"), (_mapillary_photos, "Mapillary street photos")):
        try:
            extra = fn(lat, lon)
        except Exception as e:  # noqa: BLE001 - that service is down
            note = (note + "; " if note else "") + f"{label} didn't answer ({type(e).__name__})"
            continue
        if extra:
            names.append(label)
            picked += extra
    return {"provider": " + ".join(names), "cams": picked[:n + 20], "note": note,
            "needs_key": not (_key("WINDY_API_KEY") or _key("MAPILLARY_TOKEN"))}


# --------------------------------------------------------------------------
# The local web server
# --------------------------------------------------------------------------
def _num(q: dict, name: str, lo: float, hi: float) -> float:
    v = float(q.get(name, [""])[0])
    if not (lo <= v <= hi):
        raise ValueError(name)
    return v


def _opt(q: dict, name: str, lo: float, hi: float, default: float) -> float:
    try:
        v = float(q.get(name, [""])[0])
    except ValueError:
        return default
    return v if lo <= v <= hi else default


class _Handler(BaseHTTPRequestHandler):
    server_version = "SelfEarth/2.0"

    def log_message(self, *args):  # silence the console
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode("utf-8"))

    def do_GET(self):  # noqa: N802
        global _last_poll
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):       # blocks DNS-rebinding tricks
            return self._send(403, b"forbidden", "text/plain")
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if not secrets.compare_digest(q.get("t", [""])[0], _token):
            return self._send(403, b"forbidden", "text/plain")
        p = u.path
        try:
            if p == "/":
                return self._send(200, PAGE.replace("__TOKEN__", _token).encode("utf-8"), "text/html")
            if p == "/poll":
                with _lock:
                    _last_poll = time.time()
                    cmds = _cmds[:]
                    _cmds.clear()
                return self._json({"commands": cmds})
            if p == "/state":
                st = {k: q[k][0][:80] for k in ("place", "mode") if k in q}
                for k in ("lat", "lng", "alt_km", "flights"):
                    if k in q:
                        st[k] = float(q[k][0])
                if not (-90 <= st.get("lat", 0) <= 90 and -180 <= st.get("lng", 0) <= 180):
                    return self._json({"error": "bad position"}, 400)
                st["alt_km"] = max(0.0, st.get("alt_km", 0))
                st["flights"] = max(0, min(400, int(st.get("flights", 0))))
                with _lock:
                    _state.clear()
                    _state.update(st)
                return self._json({"ok": True})
            if p == "/me":                                   # a better fix found by the browser
                fix = {"lat": _num(q, "lat", -90, 90), "lng": _num(q, "lng", -180, 180),
                       "acc": _opt(q, "acc", 0, 1e7, 100.0), "src": "browser location"}
                with _lock:
                    _me.clear()
                    _me.update(fix)
                return self._json({"ok": True})
            if p == "/api/flights":
                lat, lon = _num(q, "lat", -90, 90), _num(q, "lon", -180, 180)
                nm = int(_num(q, "nm", 5, 250))
                return self._json(_flights(lat, lon, nm))
            if p == "/api/weather":
                lat, lon = _num(q, "lat", -90, 90), _num(q, "lon", -180, 180)
                key = f"{round(lat, 1)},{round(lon, 1)}"
                data = _cached("weather", key, lambda: json.loads(
                    _fetch(UP["weather"].format(lat=lat, lon=lon))))
                return self._json(data)
            if p == "/api/reverse":
                lat, lon = _num(q, "lat", -90, 90), _num(q, "lon", -180, 180)
                return self._json({"name": _reverse(lat, lon)})
            if p == "/api/places":
                lat, lon = _num(q, "lat", -90, 90), _num(q, "lon", -180, 180)
                return self._json({"places": _places(lat, lon, int(_num(q, "r", 500, 160000)))})
            if p == "/api/cams":
                lat, lon = _num(q, "lat", -90, 90), _num(q, "lon", -180, 180)
                return self._json(_cams(lat, lon, _opt(q, "km", 0.5, 40, 8.0)))
            if p == "/api/tle":
                group = q.get("group", [""])[0]
                if group not in TLE_GROUPS:
                    return self._json({"error": "bad group"}, 400)
                text = _cached("tle", group, lambda: _fetch(
                    UP["tle"].format(group=group)).decode("utf-8", "replace"))
                return self._json({"tle": text})
            if p == "/api/quakes":
                data = _cached("quakes", "day", lambda: json.loads(_fetch(UP["quakes"])))
                out = []
                for f in (data.get("features") or [])[:600]:
                    c = (f.get("geometry") or {}).get("coordinates") or []
                    pr = f.get("properties") or {}
                    if len(c) >= 2 and pr.get("mag") is not None:
                        out.append({"lng": c[0], "lat": c[1], "mag": pr["mag"],
                                    "place": str(pr.get("place") or "")})
                return self._json({"quakes": out})
            return self._send(404, b"not found", "text/plain")
        except ValueError:
            return self._json({"error": "bad request"}, 400)
        except Exception as e:  # noqa: BLE001 - report to the page, never crash
            return self._json({"error": f"{type(e).__name__}: {e}"[:200]}, 502)


def _ensure_server() -> str:
    """Start the local server once; returns the page URL."""
    global _server, _port, _token
    with _lock:
        if _server is None:
            _token = secrets.token_urlsafe(16)
            _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            _port = _server.server_address[1]
            threading.Thread(target=_server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{_port}/?t={_token}"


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
    """App-style window (no tabs or address bar). A private profile folder makes
    it a separate process so it can be closed later."""
    global _proc
    exe = _browser_exe()
    if exe:
        profile = os.path.join(tempfile.gettempdir(), "self_earth_profile")
        try:
            _proc = subprocess.Popen(
                [exe, f"--app={url}", f"--user-data-dir={profile}",
                 "--window-size=1180,840", "--no-first-run",
                 "--no-default-browser-check", "--disable-extensions",
                 "--disable-application-cache", "--disk-cache-size=1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            _proc = None
    webbrowser.open(url)


def _window_alive() -> bool:
    return time.time() - _last_poll < ALIVE_SECONDS


def _ensure_window() -> bool:
    """Make sure the globe is open. Returns True if it had to open it."""
    url = _ensure_server()
    if _window_alive():
        return False
    with _lock:
        _cmds.clear()
    _open_window(url)
    return True


def _send_cmd(**cmd) -> None:
    with _lock:
        _cmds.append(cmd)


def _job(fn):
    """Run slow work on a thread. Returns its spoken result, or None if still busy."""
    box: dict = {}
    done = threading.Event()

    def work():
        try:
            box["t"] = fn()
        except LookupError as e:
            box["t"] = str(e)
        except Exception as e:  # noqa: BLE001
            box["t"] = f"That didn't work ({type(e).__name__}). Check the internet connection."
        finally:
            done.set()

    threading.Thread(target=work, daemon=True).start()
    return box.get("t", "") if done.wait(WAIT_SECONDS) else None


# --------------------------------------------------------------------------
# Plugin entry point
# --------------------------------------------------------------------------
LAYERS = {"flights": "flights", "aircraft": "flights", "planes": "flights",
          "airplanes": "flights", "satellites": "satellites", "sats": "satellites",
          "satellite": "satellites", "quakes": "quakes", "earthquakes": "quakes",
          "borders": "borders", "countries": "borders", "weather": "weather",
          "places": "places", "stops": "places", "stations": "places", "transport": "places",
          "landmarks": "places", "cities": "places", "poi": "places", "labels": "places",
          "cameras": "cameras", "cctv": "cameras", "webcams": "cameras", "cams": "cameras"}
LAYER_LABEL = {"flights": "aircraft", "satellites": "satellites", "quakes": "earthquakes",
               "borders": "country borders", "weather": "the weather panel",
               "places": "cities, stations and landmarks", "cameras": "cameras"}
ALIASES = {"show": "open", "start": "open", "launch": "open", "earth": "open",
           "show_earth": "open", "globe": "open", "stop": "close", "hide": "close",
           "exit": "close", "quit": "close", "rotate": "spin", "start_spin": "spin",
           "stop_spin": "stop_spinning", "stop_rotating": "stop_spinning",
           "satellite": "satellite_view", "satellite_imagery": "satellite_view",
           "real_view": "satellite_view", "hologram": "holo_view", "holographic": "holo_view",
           "map": "map_view", "map_view": "map_view", "street_map": "map_view",
           "streets": "map_view", "roads": "map_view", "street_view": "map_view",
           "goto": "go_to", "fly_to": "go_to", "zoom_to": "go_to", "show_layer": "layer_on",
           "hide_layer": "layer_off", "iss": "follow_iss", "follow": "follow_iss",
           "stop_following": "unfollow", "unfollow_iss": "unfollow", "zoom": "zoom_in",
           "reset_view": "reset", "where_am_i_looking": "where",
           "location": "locate_me", "my_location": "locate_me", "where_am_i": "locate_me",
           "find_me": "locate_me", "locate": "locate_me", "gps": "locate_me", "here": "locate_me",
           "cctv": "cameras", "webcams": "cameras", "webcam": "cameras", "footage": "cameras",
           "live_footage": "cameras", "live_cameras": "cameras", "cams": "cameras",
           "traffic_cameras": "cameras", "camera": "cameras",
           "weather_map": "weather_map", "windy": "weather_map", "radar": "weather_map",
           "weather_radar": "weather_map", "rain_map": "weather_map", "wind_map": "weather_map",
           "cloud_map": "weather_map", "clouds_map": "weather_map", "forecast_map": "weather_map",
           "satellite_map": "weather_map", "weather_satellite": "weather_map",
           "close_weather_map": "hide_weather_map", "hide_weather_map": "hide_weather_map",
           "close_map": "hide_weather_map", "hide_map": "hide_weather_map",
           "hide_google_map": "hide_weather_map", "close_google_map": "hide_weather_map",
           "hide_google_maps": "hide_weather_map", "close_google_maps": "hide_weather_map",
           "google_map": "google_map", "google_maps": "google_map", "google": "google_map",
           "googlemaps": "google_map", "googlemap": "google_map", "google_streets": "google_map",
           "google_satellite": "google_map", "google_terrain": "google_map"}
GMAP_TYPES = {"map": "m", "streets": "m", "street": "m", "roads": "m", "road": "m", "roadmap": "m",
              "satellite": "k", "imagery": "k", "terrain": "p", "hybrid": "h"}
GMAP_PLACE_WORDS = {"satellite", "terrain", "hybrid", "google", "maps", "map"}
WMAP_OVERLAYS = {"satellite": "satellite", "radar": "radar", "rain": "rain", "clouds": "clouds",
                 "cloud": "clouds", "wind": "wind", "temperature": "temp", "temp": "temp",
                 "waves": "waves", "pressure": "pressure", "humidity": "rh"}
VALID = ("open", "close", "spin", "stop_spinning", "satellite_view", "holo_view", "map_view",
         "go_to", "locate_me", "cameras", "zoom_in", "zoom_out", "reset", "layer_on", "layer_off",
         "weather", "follow_iss", "unfollow", "where", "weather_map", "hide_weather_map", "google_map")
ME_WORDS = ("me", "here", "my location", "my position", "near me", "my place", "where i am", "home")

PLUGIN = {
    "name": "earth_view",
    "description": (
        "Opens and controls an interactive 3D Earth on the PC screen. Use it when the user says "
        "'show me the Earth', 'spin it', 'satellite view', 'street map', 'go to / show me London', "
        "'zoom to Paris', 'where am I' / 'show my location' (action=locate_me: uses the saved location "
        "first, then Windows location), "
        "position and shows it), 'show cameras / CCTV / live footage of London' (action=cameras, with "
        "place), 'show flights', 'where is the ISS', 'show earthquakes' or 'hide the globe'. "
        "Going to a place shows real satellite imagery with its cities, stations and landmarks. "
        "Set 'action' to one of: open, close, spin, stop_spinning, satellite_view, holo_view, map_view, "
        "go_to, locate_me, cameras, zoom_in, zoom_out, reset, layer_on, layer_off, weather, "
        "follow_iss, unfollow, where, weather_map, hide_weather_map, google_map. ('where' only reports what the "
        "globe is currently looking at.) weather_map opens Windy's realistic weather map (satellite "
        "clouds, radar, rain, wind, temperature) for a place; put the kind in 'layer', e.g. 'satellite', "
        "'rain', 'wind', 'clouds', 'radar', 'temperature'. Use it for 'show the weather map', 'show "
        "rain over Ghana', 'satellite weather'. hide_weather_map closes it. map_view opens a real street map "
        "for your saved/current location; google_map opens Google Maps for a place or a whole country; use it "
        "for 'show the streets of X', 'show Ghana on Google Maps', 'google map of Accra', 'google "
        "satellite'; put the kind in 'layer': map (streets), satellite, terrain or hybrid. "
        "hide_weather_map also closes the Google map."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "description": "What to do. One of: open, close, spin, stop_spinning, "
                                      "satellite_view, holo_view, map_view, go_to, locate_me, cameras, "
                                      "zoom_in, zoom_out, reset, layer_on, layer_off, weather, "
                                      "follow_iss, unfollow, where, weather_map, hide_weather_map, google_map."},
            "place": {"type": "STRING",
                      "description": "A city, country or landmark. Used by go_to and cameras, and "
                                     "optionally by weather. For 'near me' use the word 'me'."},
            "layer": {"type": "STRING",
                      "description": "For layer_on / layer_off: flights, satellites, quakes, "
                                     "borders, weather, places (cities/stations/landmarks) or cameras. For weather_map: "
                                     "satellite, radar, rain, clouds, wind, temperature, waves or pressure."},
        },
        "required": ["action"],
    },
}


def _spoken_fix(fix: dict, name: str) -> str:
    acc = float(fix["acc"])
    where = name or f"{fix['lat']:.4f}, {fix['lng']:.4f}"
    if acc <= 150:
        return f"You are at {where}, within about {max(5, round(acc, -1)):.0f} metres."
    if acc <= 1500:
        return f"You are around {where}, to within about {round(acc, -1):.0f} metres."
    return (f"Your internet connection puts you near {where}, but that is only right to about the city. "
            + (_loc_note or "For your exact spot, turn on Location in Windows Settings under Privacy "
                            "and security, then ask me again.")
            + " You can also save your exact spot in self_location.json.")


def _locate_job() -> str:
    fix = _locate()
    try:
        name = _reverse(fix["lat"], fix["lng"])
    except Exception:  # noqa: BLE001 - the pin still works without a name
        name = ""
    with _lock:
        _me.clear()
        _me.update(fix, name=name)
    _send_cmd(cmd="me", lat=fix["lat"], lng=fix["lng"], acc=fix["acc"], src=fix["src"],
              name=name, refine=fix["acc"] > 100)
    return _spoken_fix(fix, name)


def _search_link(label: str) -> str:
    return ("https://www.youtube.com/results?search_query=" + urllib.parse.quote(label + " live webcam")
            + "&sp=EgJAAQ%3D%3D")


def _cameras_job(place: str) -> str:
    lat = lng = None
    label = place
    if place and place.lower().strip() in ME_WORDS:
        with _lock:
            lat, lng, label = _me.get("lat"), _me.get("lng"), _me.get("name") or "you"
        if lat is None:
            raise LookupError("Ask me 'where am I' first, then I can show the cameras near you.")
    elif place:
        hit = _geocode(place)
        if not hit:
            raise LookupError(f"I couldn't find a place called {place}.")
        lat, lng, label = hit["lat"], hit["lng"], hit["name"]
        _send_cmd(cmd="goto", lat=lat, lng=lng, alt=min(hit["alt"], 0.01), label=hit["name"], mode="sat")
    else:
        with _lock:
            st = dict(_state)
        if "lat" in st and st.get("alt_km", 99999) < 800:
            lat, lng, label = st["lat"], st["lng"], st.get("place") or "here"
        elif _me.get("lat") is not None:
            lat, lng, label = _me["lat"], _me["lng"], _me.get("name") or "you"
        else:
            raise LookupError("Which place should I show cameras for?")
    info = _cams(lat, lng)
    info["search"] = _search_link(label.split(",")[0] if label else "city")
    info["label"] = label
    _send_cmd(cmd="cams", info=info)
    n = len(info["cams"])
    if n:
        return (f"Showing {n} live camera{'s' if n != 1 else ''} near {label} from {info['provider']}. "
                "They are on the right of the globe. Click one to enlarge it.")
    why = f" ({info['note']})" if info["note"] else ""
    hint = (" For live webcams and street photos anywhere, add a free Windy or Mapillary key to "
            "self_keys.json." if info.get("needs_key") else "")
    return (f"I don't have a free public CCTV feed for {label}{why}. There is a button on screen that "
            "searches for live webcams there." + hint)


def _wmap_zoom(alt_km: float) -> int:
    for limit, z in ((6000, 3), (2500, 4), (1000, 5), (400, 6), (150, 7)):
        if alt_km > limit:
            return z
    return 8


def _wmap_job(place: str, layer: str) -> str:
    words = f"{layer} {place}".lower().replace("_", " ").split()
    overlay = next((WMAP_OVERLAYS[w] for w in words if w in WMAP_OVERLAYS), "satellite")
    p = " ".join(w for w in place.split() if w.lower() not in WMAP_OVERLAYS)
    if p and p.lower().strip() not in ME_WORDS:
        hit = _geocode(p)
        if not hit:
            raise LookupError(f"I couldn't find a place called {p}.")
        lat, lng, label, alt_km = hit["lat"], hit["lng"], hit["name"], hit["alt"] * 6371
        alt_km = max(alt_km, 150.0)
    else:
        with _lock:
            st, me = dict(_state), dict(_me)
        if p.lower().strip() in ME_WORDS and me.get("lat") is not None:
            lat, lng, label, alt_km = me["lat"], me["lng"], me.get("name") or "you", 300.0
        elif "lat" in st:
            lat, lng, label, alt_km = st["lat"], st["lng"], st.get("place") or "here", st.get("alt_km", 1500)
        elif me.get("lat") is not None:
            lat, lng, label, alt_km = me["lat"], me["lng"], me.get("name") or "you", 800.0
        else:
            raise LookupError("Which place should I show the weather map for?")
    _send_cmd(cmd="wmap", lat=lat, lng=lng, overlay=overlay, zoom=_wmap_zoom(alt_km), label=label)
    return (f"Opening the {overlay} weather map for {label}. Say rain, wind, clouds, radar or temperature "
            "to switch, or say hide the weather map.")


def _gmap_zoom(alt_km: float) -> int:
    for limit, z in ((6000, 3), (3000, 5), (1000, 6), (400, 7), (150, 8), (60, 10), (25, 12), (8, 14)):
        if alt_km > limit:
            return z
    return 16


def _resolve_place(p: str):
    """(lat, lng, label, height_km, named) for a spoken place, 'me', or wherever the globe is looking."""
    key = p.lower().strip()
    if p and key not in ME_WORDS:
        hit = _geocode(p)
        if not hit:
            raise LookupError(f"I couldn't find a place called {p}.")
        return hit["lat"], hit["lng"], hit["name"], hit["alt"] * 6371, True
    with _lock:
        st, me = dict(_state), dict(_me)
    if key in ME_WORDS and me.get("lat") is not None:
        return me["lat"], me["lng"], me.get("name") or "you", 5.0, False
    if key in ME_WORDS:
        saved = _saved_location()
        if saved:
            return saved["lat"], saved["lng"], "your saved location", 5.0, False
    if "lat" in st:
        return st["lat"], st["lng"], st.get("place") or "here", st.get("alt_km", 1500), False
    if me.get("lat") is not None:
        return me["lat"], me["lng"], me.get("name") or "you", 20.0, False
    raise LookupError("Which place should I show on Google Maps?")


def _gmap_job(place: str, layer: str) -> str:
    lw = layer.lower().replace("_", " ").split()
    pw = place.lower().split()
    t = next((GMAP_TYPES[w] for w in lw if w in GMAP_TYPES), None)
    if t is None:
        t = next((GMAP_TYPES[w] for w in pw if w in ("satellite", "terrain", "hybrid")), "m")
    p = " ".join(w for w in place.split() if w.lower() not in GMAP_PLACE_WORDS)
    lat, lng, label, alt_km, named = _resolve_place(p)
    _send_cmd(cmd="gmap", lat=lat, lng=lng, t=t, zoom=_gmap_zoom(alt_km), label=label,
              q=label if named else "")
    return (f"Opening Google Maps for {label}. Say satellite, terrain or hybrid to switch, "
            "or say hide the map.")


def _run(parameters: dict, player) -> str:
    global _proc, _last_poll
    raw = str(parameters.get("action") or "open").strip().lower().replace(" ", "_").replace("-", "_")
    action = ALIASES.get(raw, raw)
    if action not in VALID:
        return "I can: " + ", ".join(VALID) + "."
    place = str(parameters.get("place") or "").strip()
    layer = LAYERS.get(str(parameters.get("layer") or "").strip().lower().replace(" ", ""), "")

    if action == "close":
        _send_cmd(cmd="close")
        if _proc is not None and _proc.poll() is None:
            try:
                _proc.terminate()
            except Exception:
                pass
        _proc = None
        with _lock:
            _last_poll = 0.0
        return "Earth view closed."

    if action == "where":
        if not _window_alive():
            return "The Earth view isn't open."
        with _lock:
            st = dict(_state)
        if not st:
            return "The Earth view is open but hasn't reported a position yet."
        where = st.get("place") or f"{st.get('lat', 0):.2f}, {st.get('lng', 0):.2f}"
        n = int(st.get("flights", 0))
        return (f"Looking at {where} from about {st.get('alt_km', 0):.0f} km up, "
                f"{st.get('mode', 'holo')} view" + (f", with {n} aircraft in view." if n else "."))

    if action == "hide_weather_map":
        if not _window_alive():
            return "The Earth view isn't open."
        _send_cmd(cmd="wmap_close")
        return "Map closed."

    opened = _ensure_window()
    lead = "Opening the Earth. " if opened else ""

    if action == "google_map":
        text = _job(lambda: _gmap_job(place, str(parameters.get("layer") or "")))
        return lead + (text if text is not None else "Opening Google Maps.")
    if action == "weather_map":
        text = _job(lambda: _wmap_job(place, str(parameters.get("layer") or "")))
        return lead + (text if text is not None else "Opening the weather map.")

    if action == "open":
        if not opened:
            if _proc is not None and _proc.poll() is None:
                try:
                    _proc.terminate()
                    _proc.wait(timeout=2)
                except Exception:
                    pass
            _proc = None
            with _lock:
                _last_poll = 0.0
            _open_window(_ensure_server())
            opened = True
            lead = "Opening the Earth. "
        _send_cmd(cmd="mode", value="sat")
        return lead + ("The Earth is already open." if not opened else
                       "Try: go to London, where am I, street map, show cameras, show flights, "
                       "or where is the ISS.")
    if action == "locate_me":
        text = _job(_locate_job)
        return lead + (text if text is not None else
                       "Finding your location. I'll drop a pin on the globe in a moment.")
    if action == "cameras" or (action in ("layer_on",) and layer == "cameras"):
        text = _job(lambda: _cameras_job(place))
        return lead + (text if text is not None else
                       "Looking for live cameras. They will appear on the right when ready.")
    if action == "layer_off" and layer == "cameras":
        _send_cmd(cmd="layer", name="cameras", on=False)
        return lead + "Cameras off."
    if action == "spin":
        _send_cmd(cmd="spin", on=True)
        return lead + "Spinning the Earth."
    if action == "stop_spinning":
        _send_cmd(cmd="spin", on=False)
        return lead + "Stopped spinning."
    if action == "satellite_view":
        _send_cmd(cmd="mode", value="sat")
        return lead + "Satellite view."
    if action == "holo_view":
        _send_cmd(cmd="mode", value="holo")
        return lead + "Holographic view."
    if action == "map_view":
        text = _job(lambda: _gmap_job(place or "me", "map"))
        return lead + (text if text is not None else "Opening a street map for your location.")
    if action in ("zoom_in", "zoom_out"):
        _send_cmd(cmd="zoom", factor=0.45 if action == "zoom_in" else 2.2)
        return lead + ("Zooming in." if action == "zoom_in" else "Zooming out.")
    if action == "reset":
        _send_cmd(cmd="reset")
        return lead + "Back to the full Earth."
    if action == "follow_iss":
        _send_cmd(cmd="layer", name="satellites", on=True)
        _send_cmd(cmd="follow", on=True)
        return lead + "Following the International Space Station."
    if action == "unfollow":
        _send_cmd(cmd="follow", on=False)
        return lead + "Stopped following."
    if action in ("layer_on", "layer_off"):
        if not layer:
            return "Which layer: flights, satellites, quakes, borders, weather, places or cameras?"
        on = action == "layer_on"
        _send_cmd(cmd="layer", name=layer, on=on)
        note = ""
        if layer == "flights" and on:
            note = " Zoom in close to see them."
        if layer == "places" and on:
            note = " Zoom in on a city to see them."
        return lead + f"{LAYER_LABEL[layer].capitalize()} {'on' if on else 'off'}.{note}"

    if action in ("go_to", "weather"):
        if not place:
            if action == "weather":
                _send_cmd(cmd="layer", name="weather", on=True)
                return lead + "Showing the weather for where you are looking."
            return "Which place should I go to?"
        if place.lower().strip() in ME_WORDS and action == "go_to":
            text = _job(_locate_job)
            return lead + (text if text is not None else "Finding your location.")
        try:
            hit = _geocode(place)
        except Exception as e:  # noqa: BLE001
            return f"I couldn't look up {place} ({type(e).__name__}). Check the internet."
        if not hit:
            return f"I couldn't find a place called {place}."
        _send_cmd(cmd="goto", lat=hit["lat"], lng=hit["lng"], alt=hit["alt"], label=hit["name"],
                  mode="sat" if action == "go_to" else "")
        if action == "weather":
            _send_cmd(cmd="layer", name="weather", on=True)
            return lead + f"Showing the weather for {hit['name']}."
        return lead + (f"Flying to {hit['name']}. Satellite imagery is on, with its districts, stations "
                       "and landmarks. Say 'show cameras' for live footage, or 'street map'.")
    return "Not sure how to do that."


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        return _run(parameters or {}, player)
    except Exception as e:  # noqa: BLE001 - run() must never raise
        return f"The Earth view hit a problem ({type(e).__name__})."


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>SELF - EARTH</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark;--ink:#eef6ff;--muted:#91a6bb;--line:rgba(179,213,244,.17);--glass:rgba(6,15,27,.68);--accent:#8bdcff}
html,body{margin:0;height:100%;background:#02060d;color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;overflow:hidden}
#globe{position:absolute;inset:0}
.panel{position:absolute;background:var(--glass);border:1px solid var(--line);box-shadow:0 18px 48px rgba(0,0,0,.3),inset 0 1px rgba(255,255,255,.035);
 backdrop-filter:blur(18px) saturate(135%);-webkit-backdrop-filter:blur(18px) saturate(135%);border-radius:14px;
 padding:12px 15px;font-size:11px;line-height:1.55;letter-spacing:.015em;pointer-events:none}
#hud{top:18px;left:18px;min-width:190px}
#hud .eyebrow,.eyebrow{display:block;margin-bottom:7px;color:#8ba8c2;font-size:9px;font-weight:700;letter-spacing:.16em;text-transform:uppercase}
#hud .time{display:block;color:#eaf6ff;font-size:14px;letter-spacing:.02em}
#hud .coord{margin:4px 0 9px;color:#a9c0d6;font-variant-numeric:tabular-nums}
#hud .hud-row{display:flex;justify-content:space-between;gap:18px;color:var(--muted);font-size:9px;letter-spacing:.08em;text-transform:uppercase}
#hud .hud-row b{color:#d8e9f8;font-size:9px;font-weight:650}
#wx{top:18px;right:18px;display:none;min-width:165px}
#wx b{color:var(--ink);font-size:12px}
#me{top:152px;left:18px;display:none;max-width:260px;border-color:rgba(90,230,177,.25);box-shadow:0 18px 48px rgba(0,0,0,.3),inset 0 1px rgba(255,255,255,.035)}
#me b{color:#7df0be}
#msg{bottom:38px;left:50%;transform:translateX(-50%);display:none;z-index:5;max-width:min(520px,84vw);text-align:center}
#foot{bottom:12px;left:18px;max-width:58vw;font-size:9px;color:#8ca1b6;background:none;border:none;box-shadow:none;backdrop-filter:none;padding:0}
#brand{top:18px;left:50%;transform:translateX(-50%);display:flex;align-items:center;gap:9px;padding:9px 14px;border-radius:999px;
 font-size:10px;font-weight:700;letter-spacing:.14em;color:#eef8ff;white-space:nowrap}
.brand-orb{width:8px;height:8px;border-radius:50%;background:linear-gradient(135deg,#d9f6ff,#50baff);box-shadow:0 0 14px rgba(95,200,255,.9)}
.brand-divider{width:1px;height:13px;background:rgba(190,218,242,.25)}
.brand-live{display:flex;align-items:center;gap:5px;margin-left:2px;color:#93a9bf;font-size:8px;letter-spacing:.12em}
.brand-live i{width:5px;height:5px;border-radius:50%;background:#6de5ae;box-shadow:0 0 8px rgba(109,229,174,.8)}
#cams{right:18px;bottom:24px;width:300px;max-height:62vh;overflow:auto;display:none;pointer-events:auto;z-index:4}
#cams h4{margin:0 0 8px;font-size:10px;color:#ffaaa9;letter-spacing:.14em}
#cams .cam{margin:0 0 8px;cursor:pointer;border:1px solid rgba(153,192,223,.18);border-radius:10px;overflow:hidden;position:relative}
#cams .cam img{width:100%;display:block;background:#071a33;min-height:60px}
#cams .cam span{display:block;padding:6px 8px;font-size:10px;background:rgba(2,10,24,.85)}
#cams .cam.still:after{content:"PHOTO";background:rgba(40,120,220,.9)}
#cams .cam:hover{border-color:rgba(143,224,255,.65);box-shadow:0 8px 28px rgba(0,0,0,.3)}
#cams .cam:after{content:"LIVE";position:absolute;right:7px;top:7px;font-size:8px;letter-spacing:.13em;padding:3px 6px;border-radius:999px;background:rgba(255,70,79,.92);color:#fff}
.btn{display:inline-block;margin-top:4px;padding:7px 11px;border:1px solid rgba(140,205,245,.24);border-radius:999px;background:rgba(115,192,240,.1);color:#eff8ff;font-size:9px;font-weight:650;letter-spacing:.08em;cursor:pointer;pointer-events:auto;text-decoration:none;transition:background .2s,border-color .2s,transform .2s}
.btn:hover{background:rgba(115,192,240,.2);border-color:rgba(160,222,255,.56);transform:translateY(-1px)}
#view{position:fixed;inset:0;background:rgba(2,6,13,.88);backdrop-filter:blur(18px);display:none;align-items:center;justify-content:center;flex-direction:column;z-index:1000;gap:12px}
#view .box{width:min(900px,92vw);height:min(560px,62vh);display:flex;align-items:center;justify-content:center}
#view img,#view video,#view iframe{max-width:100%;max-height:100%;width:100%;height:100%;object-fit:contain;border:1px solid var(--line);border-radius:12px;background:#000}
#wmap{position:fixed;inset:0;background:#02060d;display:none;flex-direction:column;z-index:900}
#wmap .wmh{display:flex;align-items:center;gap:8px;padding:12px 16px;flex-wrap:wrap;background:rgba(5,14,26,.9);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}
#wmt{margin:0;font-size:11px;color:#d7f2ff;letter-spacing:.08em;flex:1;min-width:220px}
#wmb{display:flex;gap:6px;flex-wrap:wrap}
#wmap .btn{margin-top:0}
.btn.on{background:rgba(105,185,232,.27);border-color:rgba(143,224,255,.62)}
#wmf{flex:1;position:relative}
#wmf iframe{position:absolute;inset:0;width:100%;height:100%;border:0;background:#000}
#view h3{margin:0;font-size:11px;color:#d7f2ff;letter-spacing:.12em}
.fatal{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:15px;text-align:center;padding:30px;color:#dbeeff}
/* markers on the globe (pixel-sized, so they never grow into blobs) */
.mk{position:relative;pointer-events:auto;color:#e4f6ff;font-family:Inter,ui-sans-serif,system-ui,sans-serif;font-size:11px;text-shadow:0 2px 9px #000,0 0 3px #000}
.mk.plane{width:18px;height:18px;cursor:pointer}
.mk.plane i{display:block;width:18px;height:18px;filter:drop-shadow(0 0 2px #000)}
.mk.place{width:8px;height:8px}
.mk.place:before{content:"";position:absolute;inset:0;border-radius:50%;background:#8bdcff;box-shadow:0 0 8px rgba(75,195,255,.75);border:1px solid rgba(3,21,38,.8)}
.mk.place .t{position:absolute;left:11px;top:-4px;white-space:nowrap;letter-spacing:.01em}
.mk.station:before{background:#5fe4ad;box-shadow:0 0 8px rgba(95,228,173,.75);border-radius:2px}
.mk.attraction:before{background:#ffc76c;box-shadow:0 0 8px rgba(255,190,85,.75);border-radius:2px;transform:rotate(45deg)}
.mk.aerodrome:before{background:#cc9cff;box-shadow:0 0 8px rgba(204,156,255,.75)}
.mk.cam{width:16px;height:16px;cursor:pointer}
.mk.cam:before{content:"";position:absolute;inset:0;background:#ff5962;border:2px solid #fff;border-radius:5px;box-shadow:0 0 9px rgba(255,75,85,.8)}
.mk.cam:after{content:"";position:absolute;left:5px;top:5px;width:6px;height:6px;border-radius:50%;background:#fff}
.mk.me{width:16px;height:16px}
.mk.me:before{content:"";position:absolute;inset:0;border-radius:50%;background:#56e3aa;border:3px solid #fff;box-shadow:0 0 14px #37e08a;animation:pulse 1.6s ease-out infinite}
.mk.me .t{position:absolute;left:22px;top:-3px;white-space:nowrap;font-weight:700;color:#9dffc6;letter-spacing:.08em}
.mk.target{width:10px;height:10px}
.mk.target:before{content:"";position:absolute;inset:0;border-radius:50%;background:#b7eaff;box-shadow:0 0 12px #4cc3ff}
.mk.target .t{position:absolute;left:14px;top:-5px;white-space:nowrap;font-size:13px;font-weight:700;color:#e0f7ff}
@media(max-width:680px){#brand{top:12px}#hud{top:12px;left:12px;min-width:165px}#wx{top:12px;right:12px;min-width:130px}#me{top:140px;left:12px;max-width:230px}#cams{right:12px;bottom:22px;width:min(270px,58vw)}#foot{left:12px;bottom:9px;max-width:68vw;font-size:8px}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation-duration:.01ms!important;animation-iteration-count:1!important;scroll-behavior:auto!important;transition-duration:.01ms!important}}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(55,224,138,.8)}100%{box-shadow:0 0 0 26px rgba(55,224,138,0)}}
</style></head><body>
<div id="globe"></div>
<div class="panel" id="brand"><span class="brand-orb"></span><span>SELF</span><span class="brand-divider"></span><span>EARTH</span><span class="brand-live"><i></i>LIVE</span></div>
<div class="panel" id="hud"></div>
<div class="panel" id="me"></div>
<div class="panel" id="wx"></div>
<div class="panel" id="cams"></div>
<div class="panel" id="msg"></div>
<div class="panel" id="foot"></div>
<div id="wmap"><div class="wmh"><h3 id="wmt"></h3><span id="wmb"></span><a class="btn" id="wmo" target="_blank" rel="noopener noreferrer">OPEN ON WINDY</a><a class="btn" id="wmc">CLOSE</a></div><div id="wmf"></div></div>
<div id="view"><h3 id="vt"></h3><div class="box" id="vb"></div><a class="btn" id="vc">CLOSE</a></div>
<script src="https://cdn.jsdelivr.net/npm/satellite.js@5/dist/satellite.min.js"></script>
<script>
(function(){
const globeSources=['https://cdn.jsdelivr.net/npm/globe.gl@2','https://unpkg.com/globe.gl@2/dist/globe.gl.min.js'];
const gsapSources=['https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/gsap.min.js','https://unpkg.com/gsap@3.15.1/dist/gsap.min.js'];
let globeSourceIndex=0;
function loadGsap(done){
  let i=0;
  function next(){
    if(i>=gsapSources.length){done();return;}
    const script=document.createElement('script');script.src=gsapSources[i++];
    script.onload=()=>{if(window.gsap&&typeof window.gsap.to==='function')done();else next();};
    script.onerror=next;
    document.head.appendChild(script);
  }
  next();
}
function startEarth(){
(function(){
const TOKEN="__TOKEN__";
const R=6371;
const CLOUDY_EARTH_URL='https://clouds.matteason.co.uk/images/2048x1024/earth.jpg';
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl=u=>/^https?:\/\//i.test(u||'')?u:'';
const rad=x=>x*Math.PI/180;
const REDUCE_MOTION=!!(window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches);
function msg(t){
  const m=$('msg');m.textContent=t;clearTimeout(msg._t);
  if(window.gsap)window.gsap.killTweensOf(m);
  if(!t){m.style.display='none';m.style.opacity='';return;}
  m.style.display='block';m.style.opacity=window.gsap&&!REDUCE_MOTION?'0':'1';
  if(window.gsap&&!REDUCE_MOTION)
    window.gsap.to(m,{opacity:1,duration:0.24,ease:'power2.out'});
  msg._t=setTimeout(()=>{
    if(window.gsap&&!REDUCE_MOTION)
      window.gsap.to(m,{opacity:0,duration:0.2,onComplete:()=>{m.style.display='none';m.style.opacity='';}});
    else{m.style.display='none';m.style.opacity='';}
  },6000);
}
function revealOverlay(el){
  el.style.display='flex';
  if(window.gsap&&!REDUCE_MOTION)window.gsap.fromTo(el,{autoAlpha:0},{autoAlpha:1,duration:0.24,ease:'power2.out',overwrite:true});
  else{el.style.opacity='1';el.style.visibility='visible';}
}
function showError(t){const m=$('msg');m.textContent=t;m.style.display='block';clearTimeout(msg._t);}
window.addEventListener('error',e=>showError('Earth render error: '+(e.message||'unknown JavaScript error')));
window.addEventListener('unhandledrejection',e=>showError('Earth data error: '+String(e.reason&&e.reason.message||e.reason||'unknown error')));
async function api(path){
  const r=await fetch(path+(path.indexOf('?')>=0?'&':'?')+'t='+TOKEN);
  if(!r.ok){let m='HTTP '+r.status;try{const e=await r.json();if(e&&e.error)m+=' - '+e.error;}catch(x){}throw new Error(m);}
  const j=await r.json(); if(j&&j.error)throw new Error(j.error); return j;
}
if(typeof Globe==='undefined'){
  $('globe').innerHTML='<div class="fatal">Could not load the 3D globe library from either CDN.<br>Check your internet connection, then say "show me the Earth" again.</div>';
  return;
}
const TEX='https://cdn.jsdelivr.net/npm/three-globe/example/img/';
const S={mode:'sat',layers:{flights:true,satellites:true,quakes:true,borders:true,places:true,cameras:true},weather:false,follow:false,
  planes:[],quakes:[],sats:[],paths:[],target:null,countries:null,place:'',recs:[],
  places:[],cams:[],camInfo:null,me:null,mk:[],lastPl:null,cloudEarthUrl:null,cameraTween:null,autoRotateOnIdle:!REDUCE_MOTION};

// globe.gl owns the Three.js runtime; avoid loading a second incompatible Three.js copy.
const g=Globe()(document.getElementById('globe'));
g.globeImageUrl(TEX+'earth-blue-marble.jpg');
g.backgroundColor('#02060d').backgroundImageUrl(TEX+'night-sky.png')
  .atmosphereColor('#93bdf0').atmosphereAltitude(0.035)
  .bumpImageUrl(TEX+'earth-topology.png')
  .pointLat('lat').pointLng('lng').pointColor('color').pointAltitude('alt').pointRadius('r').pointLabel('label')
  .labelLat('lat').labelLng('lng').labelText('text').labelSize('size').labelColor('color')
  .labelDotRadius('dot').labelAltitude('alt').labelResolution(2)
  .ringLat('lat').ringLng('lng').ringMaxRadius('rr').ringPropagationSpeed(2).ringRepeatPeriod(1400)
  .ringColor(d=>t=>'rgba('+d.rgb+','+(1-t)+')')
  .pathPoints('pts').pathPointLat(p=>p[0]).pathPointLng(p=>p[1]).pathPointAlt(p=>p[2])
  .pathColor(()=>'#ffd34d').pathTransitionDuration(0);
const HAS_HTML=typeof g.htmlElementsData==='function';
if(HAS_HTML){
  g.htmlLat('lat').htmlLng('lng').htmlAltitude(d=>d.alt||0.0006).htmlElement(mkEl);
  if(typeof g.htmlTransitionDuration==='function')g.htmlTransitionDuration(0);
}
 const ctl=g.controls(); ctl.minDistance=100.1; ctl.maxDistance=700; ctl.autoRotate=false; ctl.autoRotateSpeed=0.08;   // 100.1 = about 6 km above the ground
ctl.enableDamping=true;
ctl.dampingFactor=0.055;
ctl.rotateSpeed=0.55;
ctl.zoomSpeed=0.65;
try{const cam=g.camera();cam.near=0.05;cam.updateProjectionMatrix();}catch(e){}
g.pointOfView({lat:13,lng:-24,altitude:3.8},0);
try{
  const material=g.globeMaterial();
  if(material){material.shininess=18;if(material.specular&&material.specular.setRGB)material.specular.setRGB(0.08,0.13,0.2);}
}catch(e){}
window.addEventListener('resize',()=>{g.width(window.innerWidth);g.height(window.innerHeight);});

// ---- helpers ------------------------------------------------------------------
function distKm(la1,lo1,la2,lo2){
  const a=Math.sin(rad(la2-la1)/2)**2+Math.cos(rad(la1))*Math.cos(rad(la2))*Math.sin(rad(lo2-lo1)/2)**2;
  return 2*R*Math.asin(Math.min(1,Math.sqrt(a)));
}
function animatePov(target,durationMs=2400,onComplete){
  const end={lat:+target.lat,lng:+target.lng,altitude:Math.max(0.0012,+target.altitude||2.5)};
  if(REDUCE_MOTION)durationMs=0;
  if(S.cameraTween){S.cameraTween.kill();S.cameraTween=null;}
  if(!window.gsap){
    g.pointOfView(end,durationMs);
    if(onComplete)setTimeout(onComplete,durationMs);
    return;
  }
  if(!durationMs){g.pointOfView(end,0);if(onComplete)onComplete();return;}
  const current=g.pointOfView();
  const delta=((end.lng-current.lng+540)%360)-180;
  const view={lat:current.lat,lng:current.lng,altitude:current.altitude};
  S.cameraTween=window.gsap.to(view,{lat:end.lat,lng:current.lng+delta,altitude:end.altitude,
    duration:durationMs/1000,ease:'power3.inOut',overwrite:true,
    onUpdate:()=>g.pointOfView(view,0),
    onComplete:()=>{S.cameraTween=null;g.pointOfView(end,0);if(onComplete)onComplete();}});
}
function animateIntro(){
  hud();
  if(window.gsap&&!REDUCE_MOTION){
    window.gsap.timeline({defaults:{ease:'power3.out'}})
      .fromTo('#brand',{autoAlpha:0},{autoAlpha:1,duration:0.65},0)
      .fromTo('#hud',{autoAlpha:0,x:-18},{autoAlpha:1,x:0,duration:0.72},0.12)
      .fromTo('#foot',{autoAlpha:0,y:8},{autoAlpha:1,y:0,duration:0.62},0.28);
  }
  animatePov({lat:20,lng:0,altitude:2.5},REDUCE_MOTION?0:2600,()=>{if(S.autoRotateOnIdle)ctl.autoRotate=true;});
}
function visible(lat,lng,pov){          // is this point on the side of the Earth that faces us?
  const c=Math.sin(rad(pov.lat))*Math.sin(rad(lat))+Math.cos(rad(pov.lat))*Math.cos(rad(lat))*Math.cos(rad(lng-pov.lng));
  return Math.acos(Math.max(-1,Math.min(1,c)))<Math.acos(1/(1+pov.altitude))*0.97;
}

// ---- map modes ------------------------------------------------------------------
function applyMode(){
  const sat=S.mode==='sat',map=S.mode==='map';
  g.globeImageUrl(sat?(S.cloudEarthUrl||TEX+'earth-blue-marble.jpg'):map?TEX+'earth-day.jpg':TEX+'earth-dark.jpg');
  if(typeof g.bumpScale==='function')g.bumpScale(0.0035);
  if(typeof g.atmosphereAltitude==='function')g.atmosphereAltitude(sat||map?0.035:0.2);
  if(typeof g.showGraticules==='function')g.showGraticules(S.mode==='holo');
  g.atmosphereColor(sat||map?'#93bdf0':'#4cc3ff');
  if(!sat&&!map&&S.countries&&S.layers.borders){
    g.hexPolygonsData(S.countries).hexPolygonResolution(3).hexPolygonMargin(0.42)
     .hexPolygonColor(()=>'rgba(70,175,255,0.8)');
  }else{ g.hexPolygonsData([]); }
  if(sat&&S.countries&&S.layers.borders){
    g.polygonsData(S.countries).polygonAltitude(0.001).polygonCapColor(()=>'rgba(0,0,0,0)')
     .polygonSideColor(()=>'rgba(0,0,0,0)').polygonStrokeColor(()=>'rgba(120,210,255,0.8)');
  }else{ g.polygonsData([]); }
  let foot=sat?'Imagery \u00a9 Esri, Maxar, Earthstar Geographics':map?'Map \u00a9 Esri, HERE, Garmin, OpenStreetMap contributors':'';
  if(sat&&S.cloudEarthUrl)foot+=(foot?'  \u00b7  ':'')+'Contains modified EUMETSAT data';
  if(S.places.length)foot+=(foot?'  \u00b7  ':'')+'Places \u00a9 OpenStreetMap';
  if(S.camInfo&&S.camInfo.provider)foot+=(foot?'  \u00b7  ':'')+'Cameras: '+S.camInfo.provider;
  $('foot').textContent=foot;
}

// ---- near-live cloud cover ------------------------------------------------------------
function loadCloudLayer(){
  const img=new Image();img.crossOrigin='anonymous';
  img.onload=()=>{S.cloudEarthUrl=CLOUDY_EARTH_URL;if(S.mode==='sat')applyMode();};
  img.onerror=()=>{};
  img.src=CLOUDY_EARTH_URL;
}

// ---- markers (planes, places, cameras, you) ---------------------------------------
const PLANE='<svg viewBox="0 0 24 24" width="18" height="18"><path d="M12 2l1.6 7.2L22 13v2l-8.4-1.6L13 19l2.5 1.6V22L12 21l-3.5 1v-1.4L11 19l-.6-5.6L2 15v-2l8.4-3.8z" fill="#fff" stroke="#0a3a66" stroke-width=".8"/></svg>';
function mkEl(d){
  const e=document.createElement('div');
  e.style.pointerEvents='auto';
  d.el=e;
  if(d.kind==='plane'){
    e.className='mk plane';
    const i=document.createElement('i');i.innerHTML=PLANE;i.style.transform='rotate('+(d.hdg||0)+'deg)';e.appendChild(i);
    e.setAttribute('title',(d.call||d.id)+' \u00b7 '+Math.round(d.alt_ft||0)+' ft'+(d.spd?' \u00b7 '+Math.round(d.spd)+' kt':'')+(d.type?' \u00b7 '+d.type:''));
    e.addEventListener('click',()=>msg((d.call||d.id)+'  '+Math.round(d.alt_ft||0)+' ft'+(d.spd?'  '+Math.round(d.spd)+' kt':'')+(d.type?'  '+d.type:'')));
  }else if(d.kind==='place'){
    e.className='mk place '+(['station','attraction','aerodrome'].indexOf(d.pk)>=0?d.pk:'');
    const t=document.createElement('span');t.className='t';t.textContent=d.name;e.appendChild(t);
  }else if(d.kind==='cam'){
    e.className='mk cam';e.setAttribute('title',d.name);
    e.addEventListener('click',()=>openView(d));
  }else if(d.kind==='me'){
    e.className='mk me';
    const t=document.createElement('span');t.className='t';t.textContent='YOU ARE HERE';e.appendChild(t);
  }else{
    e.className='mk target';
    const t=document.createElement('span');t.className='t';t.textContent=d.name;e.appendChild(t);
  }
  return e;
}
function pickPlaces(pov){            // keep labels from piling up: best ones first, at least a gap apart
  const out=[],used=[];
  const cand=S.places.filter(p=>visible(p.lat,p.lng,pov)).sort((a,b)=>b.pri-a.pri);
  for(const p of cand){
    if(out.length>=70)break;
    let sc=null;
    if(typeof g.getScreenCoords==='function'){try{sc=g.getScreenCoords(p.lat,p.lng,0.0006);}catch(e){}}
    if(sc){
      if(sc.x<-30||sc.y<-30||sc.x>window.innerWidth+30||sc.y>window.innerHeight+30)continue;
      if(used.some(q=>Math.abs(q.x-sc.x)<(p.pri>=3?110:80)&&Math.abs(q.y-sc.y)<20))continue;
      used.push(sc);
    }else if(out.length>=40)break;
    out.push(p);
  }
  return out;
}
function buildMarkers(){
  const pov=g.pointOfView(),mk=[];
  if(S.layers.flights&&pov.altitude<1.2)for(const a of S.planes)if(visible(a.lat,a.lng,pov))mk.push(a);
  if(S.layers.places&&pov.altitude<0.3)mk.push(...pickPlaces(pov));
  if(S.layers.cameras)for(const c of S.cams)if(visible(c.lat,c.lng,pov))mk.push(c);
  if(S.target)mk.push(S.target);
  if(S.me)mk.push(S.me);
  S.mk=mk;
  if(HAS_HTML)g.htmlElementsData(ovOpen()?[]:mk.slice());
  refreshPoints();
}

// ---- points (quakes, satellites), rings, paths --------------------------------------
function refreshPoints(){
  const pov=g.pointOfView(),k=Math.max(0.04,Math.min(1,pov.altitude/1.5));   // dots shrink as you zoom in
  const pts=[],labels=[],rings=[];
  if(S.layers.quakes){for(const q of S.quakes){
    const c=q.mag>=5?'#ff3b3b':q.mag>=3?'#ffa63b':'#ffd84d';
    pts.push({lat:q.lat,lng:q.lng,alt:0.003,r:(0.12+Math.max(0,q.mag)*0.05)*k,color:c,label:'<b>M'+q.mag+'</b><br>'+esc(q.place)});
    if(q.mag>=4.5&&rings.length<15)rings.push({lat:q.lat,lng:q.lng,rr:(2+q.mag)*k,rgb:'255,120,40'});
  }}
  if(S.layers.satellites){for(const s of S.sats){
    pts.push({lat:s.lat,lng:s.lng,alt:Math.max(s.alt/R,0.015),r:(s.iss?0.45:0.22)*k,color:s.iss?'#ff5cf0':'#ffe066',
      label:'<b>'+esc(s.name)+'</b><br>'+Math.round(s.alt)+' km'});
    if(s.iss)labels.push({lat:s.lat,lng:s.lng,text:'ISS',size:Math.max(0.05,0.9*k),color:'#ff9cf6',dot:0,alt:Math.max(s.alt/R,0.015)+0.01});
  }}
  if(S.target)rings.push({lat:S.target.lat,lng:S.target.lng,rr:Math.max(0.003,3*k),rgb:'80,200,255'});
  if(S.me)rings.push({lat:S.me.lat,lng:S.me.lng,rr:Math.max(0.0006,Math.min(2,(S.me.acc||50)/111000)),rgb:'55,224,138'});
  if(!HAS_HTML){                                  // very old globe library: plain dots
    for(const m of S.mk)pts.push({lat:m.lat,lng:m.lng,alt:0.001,r:Math.max(0.0006,pov.altitude*0.01),
      color:m.kind==='cam'?'#ff4d4d':m.kind==='me'?'#37e08a':m.kind==='plane'?'#ffffff':'#7fd6ff',label:esc(m.name||m.call||'')});
  }
  g.pointsData(pts).labelsData(labels).ringsData(rings).pathsData(S.layers.satellites?S.paths:[]);
}

// ---- satellites ----------------------------------------------------------------
function satPos(rec,date){
  try{
    const pv=satellite.propagate(rec,date); if(!pv.position)return null;
    const gd=satellite.eciToGeodetic(pv.position,satellite.gstime(date));
    return {lat:satellite.degreesLat(gd.latitude),lng:satellite.degreesLong(gd.longitude),alt:gd.height};
  }catch(e){return null;}
}
async function loadSats(){
  try{
    const seen=new Set();
    for(const grp of ['stations','visual']){
      const lines=(await api('/api/tle?group='+grp)).tle.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
      for(let i=0;i+2<lines.length&&S.recs.length<130;i+=3){
        const name=lines[i]; if(seen.has(name))continue; seen.add(name);
        try{S.recs.push({name:name,iss:/ISS \(ZARYA\)|^ISS/.test(name),rec:satellite.twoline2satrec(lines[i+1],lines[i+2])});}catch(e){}
      }
    }
  }catch(e){msg('Satellite data unavailable');}
}
function orbitPaths(){
  const iss=S.recs.find(r=>r.iss); if(!iss){S.paths=[];return;}
  const now=Date.now(),paths=[];let cur=[],prev=null;
  for(let m=0;m<=95;m++){
    const p=satPos(iss.rec,new Date(now+m*60000)); if(!p)continue;
    if(prev!==null&&Math.abs(p.lng-prev)>180){if(cur.length>1)paths.push({pts:cur});cur=[];}
    cur.push([p.lat,p.lng,Math.max(p.alt/R,0.015)]); prev=p.lng;
  }
  if(cur.length>1)paths.push({pts:cur}); S.paths=paths;
}
function tickSats(){
  const d=new Date(),out=[];
  for(const r of S.recs){const p=satPos(r.rec,d); if(p)out.push({name:r.name,iss:r.iss,lat:p.lat,lng:p.lng,alt:p.alt});}
  S.sats=out;
  if(S.follow){const i=out.find(s=>s.iss); if(i)g.pointOfView({lat:i.lat,lng:i.lng,altitude:1.6},900);}
  refreshPoints();
}

// ---- aircraft (small plane icons that keep moving between updates) -----------------------
async function tickFlights(){
  const pov=g.pointOfView();
  if(!S.layers.flights||pov.altitude>1.2){if(S.planes.length){S.planes=[];buildMarkers();}return;}
  const nm=Math.min(250,Math.max(20,Math.round(pov.altitude*R*0.5/1.852)));
  try{
    const j=await api('/api/flights?lat='+pov.lat.toFixed(3)+'&lon='+pov.lng.toFixed(3)+'&nm='+nm);
    const old=new Map(S.planes.map(p=>[p.id,p]));
    S.planes=(j.aircraft||[]).slice(0,300).map(a=>{
      const o=old.get(a.id)||{};
      Object.assign(o,{kind:'plane',id:a.id,call:a.call,lat:a.lat,lng:a.lng,alt_ft:a.alt_ft||0,spd:a.spd||0,hdg:a.hdg||0,type:a.type,
        alt:0.0005+Math.min(a.alt_ft||0,45000)/45000*0.0015});
      o._dataAt=performance.now();
      if(o.el&&o.el.firstChild)o.el.firstChild.style.transform='rotate('+o.hdg+'deg)';
      return o;
    });
    buildMarkers();
  }catch(e){S.planes=[];buildMarkers();msg('Live aircraft data is unavailable right now');}
}
S.lastMotion=performance.now();S.lastMarkerRefresh=0;
function animateAircraft(now){
  const dt=Math.min(0.1,(now-S.lastMotion)/1000);S.lastMotion=now;
  let moving=false;
  for(const a of S.planes){
    if(!a.spd||a._dataAt==null)continue;
    // Limit extrapolation to 20 seconds so stale aircraft snaps back at the next live update.
    const age=(now-a._dataAt)/1000;
    if(age>20)continue;
    const h=rad(a.hdg||0);
    const latRate=(a.spd/3600)/60;
    a.lat+=latRate*Math.cos(h)*dt;
    a.lng+=latRate*Math.sin(h)/Math.max(0.2,Math.cos(rad(a.lat)))*dt;
    if(a.lng>180)a.lng-=360;if(a.lng<-180)a.lng+=360;
    moving=true;
  }
  if(moving&&HAS_HTML&&!ovOpen()&&now-S.lastMarkerRefresh>100){
    S.lastMarkerRefresh=now;
    g.htmlElementsData(S.mk.slice());
  }
  requestAnimationFrame(animateAircraft);
}
requestAnimationFrame(animateAircraft);

// ---- quakes, weather ---------------------------------------------------------------
async function loadQuakes(){
  try{S.quakes=(await api('/api/quakes')).quakes||[];refreshPoints();}catch(e){}
}
const WX={0:'Clear',1:'Mostly clear',2:'Partly cloudy',3:'Overcast',45:'Fog',48:'Fog',51:'Drizzle',53:'Drizzle',55:'Drizzle',
  61:'Rain',63:'Rain',65:'Heavy rain',66:'Freezing rain',67:'Freezing rain',71:'Snow',73:'Snow',75:'Heavy snow',77:'Snow grains',
  80:'Showers',81:'Showers',82:'Heavy showers',85:'Snow showers',86:'Snow showers',95:'Thunderstorm',96:'Thunderstorm',99:'Thunderstorm'};
async function updateWeather(){
  const box=$('wx'); const pov=g.pointOfView();
  if(!S.weather||pov.altitude>1.6){box.style.display='none';return;}
  try{
    const q='lat='+pov.lat.toFixed(3)+'&lon='+pov.lng.toFixed(3);
    const [w,rv]=await Promise.all([api('/api/weather?'+q),api('/api/reverse?'+q).catch(()=>({name:''}))]);
    const c=w.current||{}; S.place=rv.name||'';
    box.innerHTML='<b>'+esc(S.place||'This area')+'</b><br>'+(WX[c.weather_code]||'')+'<br>'+
      Math.round(c.temperature_2m)+' \u00b0C \u00b7 '+Math.round(c.relative_humidity_2m)+'% humidity<br>Wind '+Math.round(c.wind_speed_10m)+' km/h<br>Local '+esc(String(c.time||'').slice(11,16));
    box.style.display='block';
  }catch(e){box.style.display='none';}
}

// ---- places: cities, districts, stations, landmarks ---------------------------------------
async function loadPlaces(force){
  if(!S.layers.places)return;
  const pov=g.pointOfView();
  if(pov.altitude>0.3)return;
  const r=Math.max(2500,Math.min(150000,Math.round(pov.altitude*R*1000*0.6)));
  const L=S.lastPl;
  if(!force&&L&&distKm(L.lat,L.lng,pov.lat,pov.lng)<L.r/1000*0.45&&Math.abs(Math.log(r/L.r))<0.6)return;
  S.lastPl={lat:pov.lat,lng:pov.lng,r:r};
  try{
    const j=await api('/api/places?lat='+pov.lat.toFixed(4)+'&lon='+pov.lng.toFixed(4)+'&r='+r);
    S.places=(j.places||[]).map(p=>({kind:'place',pk:p.kind,name:p.name,lat:p.lat,lng:p.lng,pri:p.pri,alt:0.0006}));
    applyMode(); buildMarkers();
  }catch(e){msg('Map places unavailable: '+((e&&e.message)||'unknown error'));}
}

// ---- cameras (CCTV) ------------------------------------------------------------------
function bust(u){return u+(u.indexOf('?')>=0?'&':'?')+'_='+Date.now();}
function setCams(info){
  S.camInfo=info||null;
  S.cams=((info&&info.cams)||[]).filter(c=>safeUrl(c.image)||safeUrl(c.video)||safeUrl(c.embed))
    .map(c=>Object.assign({kind:'cam',alt:0.0006},c));
  applyMode(); buildMarkers(); renderCamPanel();
}
function renderCamPanel(){
  const box=$('cams'),info=S.camInfo;
  if(!info||!S.layers.cameras){box.style.display='none';return;}
  box.replaceChildren();
  const h4=document.createElement('h4');h4.textContent='LIVE CAMERAS'+(info.provider?' \u00b7 '+info.provider.toUpperCase():'');box.appendChild(h4);
  if(!S.cams.length){
    const p=document.createElement('div');
    p.textContent='No free public CCTV feed found for '+(info.label||'this place')+(info.note?' ('+info.note+')':'')+'.';box.appendChild(p);
    if(info.needs_key){const k=document.createElement('div');k.style.marginTop='6px';k.textContent='Free live webcams / street photos for any place: add WINDY_API_KEY or MAPILLARY_TOKEN to self_keys.json.';box.appendChild(k);}
    if(safeUrl(info.search)){const a=document.createElement('a');a.className='btn';a.textContent='SEARCH LIVE WEBCAMS';a.href=info.search;a.target='_blank';a.rel='noopener noreferrer';box.appendChild(a);}
  }else{
    S.cams.slice(0,6).forEach(c=>{
      const d=document.createElement('div');d.className='cam'+(c.still?' still':'');
      if(safeUrl(c.image)){const im=document.createElement('img');im.referrerPolicy='no-referrer';im.alt='';im.src=c.static?c.image:bust(c.image);if(!c.static)im.dataset.base=c.image;d.appendChild(im);}
      const s=document.createElement('span');s.textContent=c.name+(c.km!=null?'  \u00b7  '+c.km+' km':'');d.appendChild(s);
      d.addEventListener('click',()=>openView(c));box.appendChild(d);
    });
    if(S.cams.length>6){const m=document.createElement('div');m.style.color='#6c8fa8';m.textContent='+'+(S.cams.length-6)+' more: click the red markers on the globe';box.appendChild(m);}
  }
  box.style.display='block';
}
setInterval(()=>{document.querySelectorAll('#cams .cam img').forEach(im=>{if(im.dataset.base)im.src=bust(im.dataset.base);});},30000);
let viewTimer=0;
function ovOpen(){return $('view').style.display==='flex'||$('wmap').style.display==='flex';}
function ovHide(){if(HAS_HTML)g.htmlElementsData([]);}
function closeView(){clearInterval(viewTimer);$('vb').replaceChildren();$('view').style.display='none';if(!ovOpen())buildMarkers();}
function openView(c){
  closeView();$('vt').textContent=c.name||'Camera';const box=$('vb');
  if(safeUrl(c.embed)){
    const f=document.createElement('iframe');f.setAttribute('sandbox','allow-scripts allow-same-origin allow-presentation');
    f.setAttribute('allow','autoplay; encrypted-media; picture-in-picture');f.referrerPolicy='strict-origin-when-cross-origin';f.src=c.embed;box.appendChild(f);
  }else if(safeUrl(c.video)){
    const v=document.createElement('video');v.autoplay=true;v.loop=true;v.muted=true;v.controls=true;v.playsInline=true;
    if(safeUrl(c.image))v.poster=c.image;v.src=c.video;
    v.addEventListener('error',()=>{if(safeUrl(c.image)){box.replaceChildren();showImg(c);}});
    box.appendChild(v);
  }else showImg(c);
  revealOverlay($('view'));ovHide();
}
function showImg(c){
  const im=document.createElement('img');im.referrerPolicy='no-referrer';im.alt='';im.src=c.static?c.image:bust(c.image);$('vb').appendChild(im);
  if(!c.static){const ms=/^nyc/.test(c.id||'')?1500:6000;let busy=false;
    viewTimer=setInterval(()=>{if(busy)return;busy=true;const n=new Image();n.referrerPolicy='no-referrer';
      n.onload=()=>{im.src=n.src;busy=false;};n.onerror=()=>{busy=false;};n.src=bust(c.image);},ms);}
}
$('vc').addEventListener('click',closeView);

// ---- Windy weather map (realistic satellite / radar / rain / wind) ------------------------
const WM=[['SATELLITE','satellite'],['RADAR','radar'],['RAIN','rain'],['CLOUDS','clouds'],['WIND','wind'],['TEMP','temp']];
const WM_OK=['satellite','radar','rain','clouds','wind','temp','waves','pressure','rh'];
const GM=[['MAP','m'],['SATELLITE','k'],['TERRAIN','p'],['HYBRID','h']];
const GM_NAME={m:'MAP',k:'SATELLITE',p:'TERRAIN',h:'HYBRID'};
let wm={kind:'windy',lat:0,lng:0,ov:'satellite',z:5,label:'',q:''};
function wmUrl(){
  if(wm.kind==='google'){
    const la=wm.lat.toFixed(5),lo=wm.lng.toFixed(5);
    return 'https://maps.google.com/maps?ll='+la+','+lo+'&q='+encodeURIComponent(wm.q||(la+','+lo))+'&z='+wm.z+'&t='+wm.ov+'&hl=en&output=embed';
  }
  const la=wm.lat.toFixed(3),lo=wm.lng.toFixed(3);
  return 'https://embed.windy.com/embed2.html?lat='+la+'&lon='+lo+'&detailLat='+la+'&detailLon='+lo+'&zoom='+wm.z+
    '&level=surface&overlay='+wm.ov+'&product=ecmwf&menu=&message=true&marker=true&calendar=now&type=map'+
    '&location=coordinates&detail=&metricWind=default&metricTemp=default&radarRange=-1';
}
function renderWmap(){
  const gg=wm.kind==='google';
  $('wmt').textContent=(gg?'GOOGLE MAPS':'WEATHER MAP')+' \u00b7 '+(wm.label||'')+' \u00b7 '+(gg?GM_NAME[wm.ov]:wm.ov.toUpperCase());
  const tb=$('wmb');tb.replaceChildren();
  (gg?GM:WM).forEach(p=>{const b=document.createElement('a');b.className='btn'+(p[1]===wm.ov?' on':'');b.textContent=p[0];
    b.addEventListener('click',()=>{wm.ov=p[1];renderWmap();});tb.appendChild(b);});
  $('wmo').textContent=gg?'OPEN ON GOOGLE':'OPEN ON WINDY';
  $('wmo').href=gg?'https://www.google.com/maps/@'+wm.lat.toFixed(5)+','+wm.lng.toFixed(5)+','+wm.z+'z'
    :'https://www.windy.com/?'+wm.ov+','+wm.lat.toFixed(3)+','+wm.lng.toFixed(3)+','+wm.z;
  const box=$('wmf');box.replaceChildren();
  const f=document.createElement('iframe');
  f.setAttribute('sandbox','allow-scripts allow-same-origin allow-popups');
  f.setAttribute('allow','fullscreen');f.referrerPolicy='strict-origin-when-cross-origin';f.src=wmUrl();
  box.appendChild(f);
}
function openWmap(c){
  const gg=c.kind==='google';
  const ov=gg?(['m','k','p','h'].indexOf(c.overlay)>=0?c.overlay:'m'):(WM_OK.indexOf(c.overlay)>=0?c.overlay:'satellite');
  wm={kind:gg?'google':'windy',lat:+c.lat,lng:+c.lng,ov:ov,z:Math.max(2,Math.min(gg?19:11,+c.zoom||5)),label:c.label||'',q:c.q||''};
  revealOverlay($('wmap'));ovHide();renderWmap();
}
function closeWmap(){$('wmf').replaceChildren();$('wmap').style.display='none';if(!ovOpen())buildMarkers();}
$('wmc').addEventListener('click',closeWmap);

// ---- you are here -------------------------------------------------------------------
function accText(m){
  const a=m.acc||0;
  return a<=150?'\u00b1'+Math.max(5,Math.round(a/10)*10)+' m':a<=1500?'\u00b1'+Math.round(a/10)*10+' m':'about the city (\u00b1'+(a/1000).toFixed(0)+' km)';
}
function setMe(m){
  S.me={kind:'me',alt:0.0006,lat:m.lat,lng:m.lng,acc:m.acc,src:m.src,name:m.name||''};
  const b=$('me');
  b.innerHTML='<b>YOU ARE HERE</b><br>'+esc(m.name||'')+'<br>'+m.lat.toFixed(5)+'\u00b0, '+m.lng.toFixed(5)+'\u00b0<br>Accuracy '+esc(accText(m))+'<br>Source: '+esc(m.src||'');
  b.style.display='block';
  buildMarkers();
}
function flyTo(lat,lng,alt,ms){
  S.follow=false;S.autoRotateOnIdle=false;ctl.autoRotate=false;
  if(S.mode==='holo'){S.mode='sat';applyMode();}
  animatePov({lat:lat,lng:lng,altitude:Math.max(0.0012,alt)},ms||2600);
  S.places=[];S.lastPl=null;
  setTimeout(()=>{loadPlaces(true);tickFlights();updateWeather();buildMarkers();},(ms||2600)+400);
}
function refineMe(){                               // ask the browser for a sharper position
  if(!navigator.geolocation)return;
  navigator.geolocation.getCurrentPosition(async pos=>{
    const acc=pos.coords.accuracy;
    if(S.me&&acc>=S.me.acc*0.7)return;
    let name=S.me?S.me.name:'';
    try{name=(await api('/api/reverse?lat='+pos.coords.latitude.toFixed(5)+'&lon='+pos.coords.longitude.toFixed(5))).name||name;}catch(e){}
    setMe({lat:pos.coords.latitude,lng:pos.coords.longitude,acc:acc,src:'browser location',name:name});
    flyTo(pos.coords.latitude,pos.coords.longitude,acc<=150?0.0015:0.004,1800);
    fetch('/me?t='+TOKEN+'&lat='+pos.coords.latitude+'&lng='+pos.coords.longitude+'&acc='+acc).catch(()=>{});
  },err=>{msg(err&&err.code===1?'Browser location blocked - click the lock icon / allow Location for this window, and turn on Windows Location':'Browser could not get a position ('+((err&&err.message)||'unknown')+')');},{enableHighAccuracy:true,timeout:20000,maximumAge:0});
}

// ---- HUD ------------------------------------------------------------------
function hud(){
  const p=g.pointOfView();
  const altitude=p.altitude*R<10?(p.altitude*R).toFixed(1):Math.round(p.altitude*R);
  const mode=S.mode==='sat'?'SATELLITE':S.mode==='map'?'STREET MAP':'HOLOGRAPHIC';
  $('hud').innerHTML='<span class="eyebrow">LIVE TELEMETRY</span><b class="time">'+new Date().toISOString().slice(11,19)+' UTC</b>'+ 
    '<div class="coord">'+p.lat.toFixed(3)+'\u00b0, '+p.lng.toFixed(3)+'\u00b0</div><div class="hud-row"><span>ALTITUDE</span><b>'+altitude+' km</b></div>'+ 
    '<div class="hud-row"><span>VIEW</span><b>'+mode+(S.layers.flights&&S.planes.length?' \u00b7 '+S.planes.length+' AIRCRAFT':'')+'</b></div>';
}
function report(){
  const p=g.pointOfView();
  fetch('/state?t='+TOKEN+'&lat='+p.lat.toFixed(3)+'&lng='+p.lng.toFixed(3)+'&alt_km='+Math.round(p.altitude*R)+
    '&mode='+S.mode+'&flights='+S.planes.length+'&place='+encodeURIComponent(S.target?S.target.name:S.place)).catch(()=>{});
}

// ---- commands from Self ---------------------------------------------------
function exec(c){
  switch(c.cmd){
    case 'spin': S.autoRotateOnIdle=!!c.on;ctl.autoRotate=!!c.on;ctl.autoRotateSpeed=c.on?0.35:0.08;if(c.on)S.follow=false; break;
    case 'mode': S.mode=c.value==='sat'?'sat':c.value==='map'?'map':'holo'; applyMode(); break;
    case 'goto':
      S.target={kind:'target',lat:c.lat,lng:c.lng,name:c.label||'',alt:0.0006};
      if(c.mode&&S.mode!=='map'){S.mode=c.mode;}
      applyMode(); flyTo(c.lat,c.lng,c.alt||0.05,2600); buildMarkers(); break;
    case 'me':
      if(S.mode==='holo'){S.mode='sat';applyMode();}
      setMe({lat:c.lat,lng:c.lng,acc:c.acc,src:c.src,name:c.name});
      flyTo(c.lat,c.lng,c.acc<=150?0.0015:c.acc<=1500?0.004:0.012,2600);
      if(c.refine)refineMe(); break;
    case 'cams': setCams(c.info); break;
    case 'wmap': openWmap(c); break;
    case 'gmap': openWmap(Object.assign({},c,{kind:'google',overlay:c.t})); break;
    case 'wmap_close': closeWmap(); break;
    case 'zoom':{const p=g.pointOfView();animatePov({lat:p.lat,lng:p.lng,altitude:Math.min(4,Math.max(0.0012,p.altitude*c.factor))},900);
      setTimeout(()=>{tickFlights();updateWeather();loadPlaces();buildMarkers();},1200); break;}
    case 'layer':
      if(c.name==='weather'){S.weather=!!c.on; updateWeather();}
      else{S.layers[c.name]=!!c.on; if(c.name==='flights'&&c.on)tickFlights(); if(c.name==='borders')applyMode();
        if(c.name==='places'&&c.on)loadPlaces(true); if(c.name==='cameras')renderCamPanel(); buildMarkers();}
      break;
    case 'follow': S.follow=!!c.on; if(c.on){S.autoRotateOnIdle=false;ctl.autoRotate=false;} break;
    case 'reset': S.follow=false; S.autoRotateOnIdle=!REDUCE_MOTION;S.target=null;S.places=[];S.lastPl=null;S.mode='sat';applyMode();animatePov({lat:20,lng:0,altitude:2.5},1500,()=>{ctl.autoRotate=S.autoRotateOnIdle;});buildMarkers();break;
    case 'close': try{window.close();}catch(e){} break;
  }
}
async function poll(){
  try{const j=await api('/poll'); (j.commands||[]).forEach(exec);}catch(e){}
}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){if($('view').style.display==='flex')closeView();else closeWmap();}});

// ---- start ----------------------------------------------------------------
async function loadCountries(){
  const urls=['https://cdn.jsdelivr.net/gh/vasturiano/globe.gl/example/datasets/ne_110m_admin_0_countries.geojson',
    'https://raw.githubusercontent.com/vasturiano/globe.gl/master/example/datasets/ne_110m_admin_0_countries.geojson'];
  for(const u of urls){
    try{const r=await fetch(u); if(r.ok){S.countries=(await r.json()).features.filter(f=>f.properties&&f.properties.ISO_A2!=='AQ'); applyMode(); return;}}catch(e){}
  }
}
applyMode();animateIntro();loadCloudLayer();loadCountries();loadQuakes();loadSats().then(()=>{orbitPaths();tickSats();});
g.onZoom(()=>{
  clearTimeout(S.mt);S.mt=setTimeout(buildMarkers,250);
  clearTimeout(S.wt);S.wt=setTimeout(()=>{tickFlights();updateWeather();loadPlaces();},1500);
});
setInterval(poll,600); setInterval(hud,500); setInterval(report,2000);
setInterval(tickSats,1000); setInterval(orbitPaths,60000);
setInterval(tickFlights,15000); setInterval(loadQuakes,300000);
msg('Earth online. Ask Self: go to London, where am I, street map, or show cameras.');
window.__earth={S,exec,buildMarkers,setCams,setMe,openView};
})();
}
function loadGlobe(){
  if(globeSourceIndex>=globeSources.length){
    document.getElementById('globe').innerHTML='<div class="fatal">Could not load the 3D globe library from either CDN.<br>Check your internet connection, then say "show me the Earth" again.</div>';
    return;
  }
  const script=document.createElement('script');script.src=globeSources[globeSourceIndex++];
  script.onload=()=>{if(typeof Globe==='function')loadGsap(startEarth);else loadGlobe();};
  script.onerror=loadGlobe;
  document.head.appendChild(script);
}
loadGlobe();
})();
</script></body></html>
"""
