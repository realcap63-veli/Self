"""
plugins/self_face.py — SELF Face (drop-in plugin).

One file, no edits to ui_py.py: on load it finds the running window, swaps in the
realistic face, and attaches the desktop companion. See section 4 at the bottom.

Three things live here:

1. RealisticAvatar  — a drop-in replacement for HoloAvatar. Same interface
   (SPAN, step(), paint(), glance()), but a shaded, lit human face: skin with
   light falloff, almond eyes with iris/pupil/specular/lids/lashes, brows,
   nose shading, lips that follow the viseme stream, blinking, saccades,
   breathing, head sway and a handful of emotes.

2. MiniFace        — the small always-on-top face that lives on the desktop
   while the main window is minimised. Draggable, follows the cursor with its
   eyes, shows a ring that reflects state, plays a pop-in / pop-out animation.

3. Companion       — the controller that glues it together:
      * minimise  -> the window "genie"-shrinks into the mini face
      * click     -> the mini face expands back into the window
      * app opens -> the face notices, looks, reacts, and (optionally) scans
      * scan      -> screenshot + window list handed to the assistant
      * voice     -> "hide" hides the face, "Hey Self" / "Self" wakes it
      * tray icon -> a manual way back when everything is hidden

Nothing here is required for the main app to run: ui_py imports it inside a
try/except, and every public entry point swallows its own errors.
"""
from __future__ import annotations

import datetime
import functools
import json
import math
import os
import platform
import random
import re
import subprocess
import sys
import threading
import time
import traceback
import types
from pathlib import Path

import psutil

from PyQt6.QtCore import (
    QBuffer, QByteArray, QEasingCurve, QEvent, QIODevice, QLineF, QObject, QPoint,
    QPointF, QRect, QRectF, Qt, QThread, QTimer, QVariantAnimation, pyqtSignal,
)
from PyQt6.QtGui import (
    QAction, QBrush, QColor, QConicalGradient, QCursor, QFont, QFontMetrics,
    QGuiApplication, QIcon, QLinearGradient, QPainter, QPainterPath, QPen,
    QPixmap, QRadialGradient, QTextOption,
)
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

__all__ = ["RealisticAvatar", "MiniFace", "Companion", "parse_voice_command",
           "install", "uninstall", "get_companion"]

_IS_WIN = platform.system() == "Windows"
_NO_WINDOW: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if _IS_WIN else {}

# ── diagnostics ────────────────────────────────────────────────────────────────
# PyQt6 aborts the whole program when a Python exception escapes a paint event,
# a timer or a slot. Everything Qt can call into goes through _safe(), which
# writes the traceback to plugins/self_face.log instead and carries on.
_LOG_PATH = None
_ERR_SEEN: dict = {}


def _log(msg: str) -> None:
    global _LOG_PATH
    try:
        if _LOG_PATH is None:
            try:
                base = Path(__file__).resolve().parent
            except Exception:
                base = Path.cwd()
            _LOG_PATH = base / "self_face.log"
            try:
                if _LOG_PATH.exists() and _LOG_PATH.stat().st_size > 200_000:
                    _LOG_PATH.write_text("", encoding="utf-8")
            except Exception:
                pass
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%H:%M:%S}  {msg}\n")
    except Exception:
        pass


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except Exception:
            name = getattr(fn, "__qualname__", "?")
            n = _ERR_SEEN.get(name, 0)
            if n < 3:
                _ERR_SEEN[name] = n + 1
                _log(f"ERROR in {name}:\n{traceback.format_exc()}")
            return None
    return wrapper


def _safe_class(cls):
    for name, val in list(vars(cls).items()):
        if name != "__init__" and isinstance(val, types.FunctionType):
            setattr(cls, name, _safe(val))
    return cls


# ═════════════════════════════════════════════════════════════════════════════
#  small helpers
# ═════════════════════════════════════════════════════════════════════════════
def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _smooth(e0: float, e1: float, x: float) -> float:
    t = _clamp((x - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _mix(a, b, t: float):
    return (int(_lerp(a[0], b[0], t)), int(_lerp(a[1], b[1], t)), int(_lerp(a[2], b[2], t)))


def _q(rgb, a: int = 255) -> QColor:
    return QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]), int(a))


def _ca(col, a: float) -> QColor:
    c = QColor(col)
    c.setAlpha(int(_clamp(a, 0, 255)))
    return c


def _bez(p0, p1, p2, p3, t: float):
    m = 1.0 - t
    return (m**3 * p0[0] + 3 * m * m * t * p1[0] + 3 * m * t * t * p2[0] + t**3 * p3[0],
            m**3 * p0[1] + 3 * m * m * t * p1[1] + 3 * m * t * t * p2[1] + t**3 * p3[1])


# ═════════════════════════════════════════════════════════════════════════════
#  1.  REALISTIC AVATAR
# ═════════════════════════════════════════════════════════════════════════════
class RealisticAvatar:
    """A lit, shaded human face drawn entirely with QPainter (no GPU, no assets).

    Everything is authored in "head units": x in [-0.8, 0.8] across the face,
    y from the top of the hair (-1.0) to the base of the shoulders (1.4). The
    painter is scaled by the HUD's radius, so one set of pre-built paths and
    brushes serves every size, from the 110 px mini face to a fullscreen HUD.
    """

    SPAN = 2.4              # figure height in units of r (HudCanvas layout)
    MINI = (0.93, -0.085)   # (radius as a fraction of the orb, origin y-offset)

    _SKINS = {
        "fair":   ((247, 214, 192), (231, 186, 160), (164, 110, 90)),
        "light":  ((242, 205, 178), (224, 172, 142), (150, 96, 74)),
        "medium": ((226, 180, 142), (198, 147, 108), (126, 80, 58)),
        "tan":    ((205, 152, 110), (176, 120, 82), (108, 66, 46)),
        "deep":   ((150, 104, 76), (120, 78, 54), (72, 44, 32)),
    }

    # brow_l / brow_r: raise (-1..1)  tilt: -1 worried .. +1 stern
    # smile: -0.3..1   eye: lid openness multiplier   mouth: resting open
    _EMOTES = {
        "neutral": dict(brow_l=0.00, brow_r=0.00, tilt=0.0, smile=0.14, eye=1.00, mouth=0.0),
        "listen":  dict(brow_l=0.18, brow_r=0.18, tilt=0.0, smile=0.22, eye=1.04, mouth=0.0),
        "speak":   dict(brow_l=0.05, brow_r=0.05, tilt=0.0, smile=0.18, eye=0.98, mouth=0.0),
        "think":   dict(brow_l=-0.05, brow_r=0.55, tilt=0.3, smile=0.02, eye=0.82, mouth=0.0),
        "muted":   dict(brow_l=-0.10, brow_r=-0.10, tilt=0.2, smile=-0.10, eye=0.92, mouth=0.0),
        "smile":   dict(brow_l=0.15, brow_r=0.15, tilt=0.0, smile=0.95, eye=0.86, mouth=0.0),
        "surprise": dict(brow_l=1.00, brow_r=1.00, tilt=0.0, smile=0.0, eye=1.28, mouth=0.32),
        "alert":   dict(brow_l=0.55, brow_r=0.55, tilt=0.0, smile=0.30, eye=1.18, mouth=0.0),
        "focus":   dict(brow_l=-0.40, brow_r=-0.40, tilt=0.5, smile=0.0, eye=0.74, mouth=0.0),
        "curious": dict(brow_l=0.10, brow_r=0.85, tilt=0.25, smile=0.28, eye=1.06, mouth=0.0),
        "sleepy":  dict(brow_l=-0.10, brow_r=-0.10, tilt=0.0, smile=0.05, eye=0.30, mouth=0.0),
    }

    def __init__(self, skin: str = "light", hair=(40, 30, 26), eyes=(72, 120, 142)):
        sk = self._SKINS.get(str(skin).lower(), self._SKINS["light"])
        self._skin_hi, self._skin, self._skin_lo = sk
        self._hair = tuple(hair)
        self._eye = tuple(eyes)

        self.t = 0.0
        self.drowsy = 0.0           # 0..1, set from outside (companion idle logic)
        self.p = {
            "brow_l": 0.0, "brow_r": 0.0, "tilt": 0.0, "smile": 0.14, "eye": 1.0,
            "open": 0.0, "wide": 0.5, "gx": 0.0, "gy": 0.0,
            "roll": 0.0, "hx": 0.0, "hy": 0.0, "pupil": 0.5,
        }
        self._glance = (0.0, 0.0)
        self._glance_until = 0.0
        self._follow = None
        self._sacc = (0.0, 0.0)
        self._next_sacc = 1.0
        self._blink_at = None
        self._blink = 1.0
        self._next_blink = 2.4
        self._emote = None
        self._emote_until = 0.0
        self._amp = 0.0
        self._state = ""
        self._speaking = False
        self._muted = False
        self._build()

    # ── public control ───────────────────────────────────────────────────────
    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        self._glance = (_clamp(float(dx), -1.0, 1.0), _clamp(float(dy), -1.0, 1.0))
        self._glance_until = self.t + max(0.05, float(hold))

    def follow(self, dx: float, dy: float) -> None:
        """Persistent gaze target (the mini face uses it to track the cursor)."""
        self._follow = (_clamp(float(dx), -1.0, 1.0), _clamp(float(dy), -1.0, 1.0))

    def clear_follow(self) -> None:
        self._follow = None

    def emote(self, name: str, dur: float = 2.0) -> None:
        if name in self._EMOTES:
            self._emote = name
            self._emote_until = self.t + max(0.1, float(dur))

    # ── animation ────────────────────────────────────────────────────────────
    @_safe
    def step(self, dt, amp, speaking=False, muted=False, state="",
             v_open=None, v_wide=0.0, v_level=None, v_seq=None, v_hop=0.02, **_):
        dt = _clamp(float(dt or 0.0), 0.0, 0.1)
        self.t += dt
        t = self.t
        st = str(state or "").upper()
        self._amp = _clamp(float(amp or 0.0), 0.0, 1.0)
        self._state, self._speaking, self._muted = st, bool(speaking), bool(muted)
        asleep = ("SLEEP" in st) or ("STANDBY" in st)
        thinking = st in ("THINKING", "PROCESSING")
        listening = st == "LISTENING"
        P = self.p

        # emotion target ------------------------------------------------------
        emo = None
        if self._emote is not None:
            if t < self._emote_until:
                emo = self._EMOTES[self._emote]
            else:
                self._emote = None
        if emo is None:
            if thinking:
                emo = self._EMOTES["think"]
            elif speaking:
                emo = self._EMOTES["speak"]
            elif listening:
                emo = self._EMOTES["listen"]
            elif muted:
                emo = self._EMOTES["muted"]
            else:
                emo = self._EMOTES["neutral"]

        eye_t = 0.06 if asleep else emo["eye"]
        eye_t *= (1.0 - 0.62 * _clamp(self.drowsy, 0.0, 1.0))
        boost = self._amp * 0.6 if speaking else 0.0
        k = 1.0 - math.exp(-dt * 7.0)
        for key, val in (("brow_l", emo["brow_l"] + boost), ("brow_r", emo["brow_r"] + boost * 0.7),
                         ("tilt", emo["tilt"]), ("smile", emo["smile"]), ("eye", eye_t)):
            P[key] += (val - P[key]) * k

        pupil_t = 0.5 + (0.14 if listening else 0.0) - (0.10 if thinking else 0.0)
        if self._emote in ("surprise", "alert"):
            pupil_t += 0.22
        P["pupil"] += (pupil_t - P["pupil"]) * (1.0 - math.exp(-dt * 4.0))

        # gaze ----------------------------------------------------------------
        glancing = t < self._glance_until
        if glancing:
            gx, gy = self._glance
        elif self._follow is not None:
            gx, gy = self._follow
        else:
            if t >= self._next_sacc:
                bx, by = (0.45, -0.45) if thinking else (0.0, 0.0)
                spread = 0.14 if listening else 0.34
                self._sacc = (bx + random.uniform(-spread, spread),
                              by + random.uniform(-spread * 0.6, spread * 0.6))
                self._next_sacc = t + random.uniform(1.0, 3.6)
            gx, gy = self._sacc
        if asleep or self.drowsy > 0.7:
            gy = max(gy, 0.3)
        kg = 1.0 - math.exp(-dt * (18.0 if glancing else 10.0))
        P["gx"] += (gx - P["gx"]) * kg
        P["gy"] += (gy - P["gy"]) * kg

        # head -----------------------------------------------------------------
        roll_t = 1.2 * math.sin(t * 0.41) + P["gx"] * 2.2 + emo["tilt"] * 4.0
        hy_t = 0.006 * math.sin(t * 0.9) + 0.02 * self.drowsy
        if speaking:
            roll_t += self._amp * 1.6 * math.sin(t * 6.1)
            hy_t += self._amp * 0.014 * math.sin(t * 7.7)
        k2 = 1.0 - math.exp(-dt * 5.0)
        P["roll"] += (roll_t - P["roll"]) * k2
        P["hx"] += (P["gx"] * 0.035 - P["hx"]) * k2
        P["hy"] += (hy_t - P["hy"]) * k2

        # mouth ---------------------------------------------------------------
        # v_open is openness 0..1; v_wide is width 0 (rounded "oo") .. 1 (wide "ee").
        if v_open is not None:
            o_t = _clamp(float(v_open), 0.0, 1.0)
            w_t = 0.35 + 0.65 * _clamp(float(v_wide or 0.0), 0.0, 1.0)
            if v_seq:
                # a consonant closure is only ~2 frames long; if one went by
                # since the last tick, honour it rather than the frame we landed on
                try:
                    mn = min(float(f[1]) for f in v_seq)
                    if mn < 0.10:
                        o_t = min(o_t, mn + 0.04)
                except Exception:
                    pass
        elif speaking or self._amp > 0.03:
            o_t = _clamp(self._amp * 1.6, 0.0, 1.0) * (0.75 + 0.25 * math.sin(t * 19.0))
            w_t = 0.5 + 0.22 * math.sin(t * 8.3)
        else:
            o_t, w_t = emo.get("mouth", 0.0), 0.5
        rate = 38.0 if o_t > P["open"] else 24.0
        P["open"] += (o_t - P["open"]) * (1.0 - math.exp(-dt * rate))
        P["wide"] += (w_t - P["wide"]) * (1.0 - math.exp(-dt * 20.0))

        # blink ----------------------------------------------------------------
        blink = 1.0
        if self._blink_at is None and t >= self._next_blink:
            self._blink_at = t
        if self._blink_at is not None:
            u = (t - self._blink_at) / 0.18
            if u >= 1.0:
                self._blink_at = None
                self._next_blink = t + (0.2 if random.random() < 0.12 else random.uniform(2.2, 5.8))
            else:
                c = u / 0.38 if u < 0.38 else 1.0 - (u - 0.38) / 0.62
                c = c * c * (3.0 - 2.0 * c)
                blink = 1.0 - c
        self._blink = blink

    # ── pre-built geometry & brushes (unit space) ────────────────────────────
    def _build(self) -> None:
        hi, base, lo = self._skin_hi, self._skin, self._skin_lo
        shade = _mix(base, lo, 0.7)

        fp = QPainterPath()
        fp.moveTo(0, -0.93)
        fp.cubicTo(0.58, -0.93, 0.80, -0.55, 0.80, -0.10)
        fp.cubicTo(0.80, 0.30, 0.70, 0.62, 0.52, 0.85)
        fp.cubicTo(0.40, 1.00, 0.20, 1.10, 0.0, 1.10)
        fp.cubicTo(-0.20, 1.10, -0.40, 1.00, -0.52, 0.85)
        fp.cubicTo(-0.70, 0.62, -0.80, 0.30, -0.80, -0.10)
        fp.cubicTo(-0.80, -0.55, -0.58, -0.93, 0, -0.93)
        fp.closeSubpath()
        self.face_path = fp

        g = QRadialGradient(-0.18, -0.30, 1.30)
        g.setColorAt(0.0, _q(hi))
        g.setColorAt(0.55, _q(base))
        g.setColorAt(1.0, _q(shade))
        self.b_face = QBrush(g)

        g = QLinearGradient(-0.8, 0, 0.8, 0)                    # key light from the left
        g.setColorAt(0.0, _q(lo, 0))
        g.setColorAt(0.5, _q(lo, 0))
        g.setColorAt(1.0, _q(lo, 105))
        self.b_side = QBrush(g)

        g = QLinearGradient(0, 0.45, 0, 1.12)                   # under-chin falloff
        g.setColorAt(0.0, _q(lo, 0))
        g.setColorAt(1.0, _q(lo, 90))
        self.b_jaw = QBrush(g)

        def soft(cx, cy, r, col, a):
            gg = QRadialGradient(cx, cy, r)
            gg.setColorAt(0.0, QColor(col[0], col[1], col[2], a))
            gg.setColorAt(1.0, QColor(col[0], col[1], col[2], 0))
            return QBrush(gg)

        self.b_forehead = soft(-0.12, -0.60, 0.50, (255, 244, 236), 55)
        self.b_cheek_r = soft(0.43, 0.33, 0.22, (226, 104, 108), 60)
        self.b_cheek_l = soft(-0.43, 0.33, 0.22, (226, 104, 108), 44)
        self.b_bone_l = soft(-0.45, 0.14, 0.18, (255, 240, 230), 40)
        self.b_bag_r = soft(0.32, 0.07, 0.19, lo, 50)
        self.b_bag_l = soft(-0.32, 0.07, 0.19, lo, 40)
        self.b_tip = soft(-0.015, 0.255, 0.085, (255, 238, 228), 120)
        self.b_ala = soft(0.0, 0.0, 0.07, (255, 228, 214), 50)
        self.b_temple_r = soft(0.74, -0.30, 0.22, lo, 70)
        self.b_temple_l = soft(-0.74, -0.30, 0.22, lo, 38)

        g = QLinearGradient(0.07, 0, 0.17, 0)                   # shadow side of the nose
        g.setColorAt(0.0, _q(lo, 0)); g.setColorAt(0.5, _q(lo, 62)); g.setColorAt(1.0, _q(lo, 0))
        self.b_nose_r = QBrush(g)
        g = QLinearGradient(-0.17, 0, -0.07, 0)
        g.setColorAt(0.0, _q(lo, 0)); g.setColorAt(0.5, _q(lo, 28)); g.setColorAt(1.0, _q(lo, 0))
        self.b_nose_l = QBrush(g)

        # ears
        g = QRadialGradient(0, 0, 0.14)
        g.setColorAt(0.0, _q(base)); g.setColorAt(1.0, _q(shade))
        self.b_ear = QBrush(g)

        # hair --------------------------------------------------------------
        hr = self._hair
        hair_lo, hair_hi = _mix(hr, (0, 0, 0), 0.25), _mix(hr, (255, 235, 220), 0.22)
        back = QPainterPath()
        back.moveTo(-0.86, -0.08)
        back.cubicTo(-0.97, -0.72, -0.62, -1.06, 0, -1.06)
        back.cubicTo(0.62, -1.06, 0.97, -0.72, 0.86, -0.08)
        back.cubicTo(0.88, 0.16, 0.84, 0.30, 0.78, 0.36)
        back.lineTo(-0.78, 0.36)
        back.cubicTo(-0.84, 0.30, -0.88, 0.16, -0.86, -0.08)
        back.closeSubpath()
        self.hair_back = back
        g = QLinearGradient(0, -1.0, 0, 0.3)
        g.setColorAt(0.0, _q(hair_hi)); g.setColorAt(1.0, _q(hair_lo))
        self.b_hair_back = QBrush(g)

        front = QPainterPath()
        front.moveTo(-0.83, -0.12)
        front.cubicTo(-0.93, -0.64, -0.60, -1.03, 0, -1.03)
        front.cubicTo(0.60, -1.03, 0.93, -0.64, 0.83, -0.12)
        front.cubicTo(0.80, -0.30, 0.70, -0.50, 0.48, -0.62)
        front.cubicTo(0.30, -0.72, 0.05, -0.74, -0.12, -0.66)
        front.cubicTo(-0.30, -0.58, -0.55, -0.52, -0.68, -0.30)
        front.cubicTo(-0.74, -0.22, -0.80, -0.16, -0.83, -0.12)
        front.closeSubpath()
        self.hair_front = front
        g = QLinearGradient(-0.8, -1.0, 0.8, -0.2)
        g.setColorAt(0.0, _q(hair_hi)); g.setColorAt(0.5, _q(hr)); g.setColorAt(1.0, _q(hair_lo))
        self.b_hair_front = QBrush(g)

        rng = random.Random(7)
        self.hair_strands = []
        for _ in range(26):
            x0 = rng.uniform(-0.70, 0.70)
            y0 = -1.0 + 0.30 * x0 * x0 + rng.uniform(0.0, 0.05)
            x1 = x0 * 0.92 - 0.10 + rng.uniform(-0.05, 0.05)
            y1 = y0 + rng.uniform(0.22, 0.36)
            sp = QPainterPath()
            sp.moveTo(x0, y0)
            sp.quadTo((x0 + x1) / 2 + rng.uniform(-0.06, 0.06), (y0 + y1) / 2, x1, y1)
            self.hair_strands.append(sp)

        # eyes ----------------------------------------------------------------
        er = self._eye
        light, dark = _mix(er, (255, 255, 255), 0.45), _mix(er, (0, 0, 0), 0.55)
        g = QRadialGradient(0, 0, 0.074)
        g.setColorAt(0.00, _q(dark)); g.setColorAt(0.35, _q(light))
        g.setColorAt(0.72, _q(er)); g.setColorAt(0.94, _q(dark)); g.setColorAt(1.0, QColor(10, 16, 20))
        self.b_iris = QBrush(g)
        irng = random.Random(11)
        self.iris_lines = []
        for i in range(34):
            a = (i / 34.0) * math.tau + irng.uniform(-0.05, 0.05)
            r1 = irng.uniform(0.056, 0.071)
            self.iris_lines.append((QLineF(math.cos(a) * 0.031, math.sin(a) * 0.031,
                                           math.cos(a) * r1, math.sin(a) * r1), i % 2 == 0))
        g = QRadialGradient(0, 0, 0.21)
        g.setColorAt(0.0, QColor(247, 243, 239)); g.setColorAt(0.7, QColor(233, 223, 217))
        g.setColorAt(1.0, QColor(188, 158, 150))
        self.b_sclera = QBrush(g)
        g = QLinearGradient(0, -0.11, 0, 0.0)
        g.setColorAt(0.0, QColor(55, 28, 24, 165)); g.setColorAt(1.0, QColor(55, 28, 24, 0))
        self.b_lidshadow = QBrush(g)

        # brows: tiny hair strokes in brow-local space
        brng = random.Random(5)
        self.brow_strokes = []
        for i in range(18):
            u = i / 17.0
            x = -0.18 + u * 0.40
            y = 0.012 - 0.050 * (u ** 0.8) + brng.uniform(-0.004, 0.012)
            self.brow_strokes.append(QLineF(x, y + 0.014, x + 0.034, y - 0.014 - 0.01 * u))
        self.brow_color = _mix(self._hair, (90, 70, 60), 0.15)

        # lips
        self.lip_base = _mix(base, (168, 72, 84), 0.62)

    # ── painting ─────────────────────────────────────────────────────────────
    @_safe
    def paint(self, p: QPainter, cx: float, cy: float, r: float, main, acc, bg) -> None:
        main, acc, bg = QColor(main), QColor(acc), QColor(bg)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.translate(cx, cy)
        p.scale(r, r)
        p.setClipRect(QRectF(-1.7, -1.14, 3.4, 2.56), Qt.ClipOperation.IntersectClip)
        try:
            P = self.p
            t = self.t

            # halo ------------------------------------------------------------
            g = QRadialGradient(0, 0.1, 1.55)
            g.setColorAt(0.0, _ca(main, 60)); g.setColorAt(0.6, _ca(main, 22)); g.setColorAt(1.0, _ca(main, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(g))
            p.drawEllipse(QPointF(0, 0.1), 1.55, 1.55)

            # body ------------------------------------------------------------
            breath = math.sin(t * 1.25)
            p.save()
            p.translate(0, breath * 0.008)
            self._paint_body(p, bg, main)
            p.restore()

            # head ------------------------------------------------------------
            p.save()
            p.translate(P["hx"], 0.95 + P["hy"])
            p.rotate(P["roll"])
            p.translate(0, -0.95)
            self._paint_head(p, main, acc)
            p.restore()
        finally:
            p.restore()

    def _paint_body(self, p: QPainter, bg: QColor, main: QColor) -> None:
        base, lo = self._skin, self._skin_lo
        # shoulders / clothing
        sh = QPainterPath()
        sh.moveTo(-1.3, 1.7); sh.lineTo(-1.3, 1.38)
        sh.cubicTo(-1.25, 1.22, -0.85, 1.15, -0.40, 1.10)
        sh.lineTo(0.40, 1.10)
        sh.cubicTo(0.85, 1.15, 1.25, 1.22, 1.3, 1.38)
        sh.lineTo(1.3, 1.7); sh.closeSubpath()
        g = QLinearGradient(0, 1.1, 0, 1.5)
        g.setColorAt(0.0, QColor(52, 62, 74)); g.setColorAt(1.0, QColor(18, 22, 28))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(g))
        p.drawPath(sh)
        p.setPen(QPen(_ca(main, 120), 0.014))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(sh)

        # neck with a V neckline
        nk = QPainterPath()
        nk.moveTo(-0.29, 0.70)
        nk.cubicTo(-0.29, 0.95, -0.31, 1.10, -0.38, 1.20)
        nk.lineTo(0.0, 1.44)
        nk.lineTo(0.38, 1.20)
        nk.cubicTo(0.31, 1.10, 0.29, 0.95, 0.29, 0.70)
        nk.closeSubpath()
        g = QLinearGradient(-0.3, 0, 0.3, 0)
        g.setColorAt(0.0, _q(_mix(base, self._skin_hi, 0.2))); g.setColorAt(1.0, _q(_mix(base, lo, 0.55)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(g))
        p.drawPath(nk)
        g = QLinearGradient(0, 0.72, 0, 1.12)                   # the jaw's shadow on the neck
        g.setColorAt(0.0, _q(lo, 175)); g.setColorAt(1.0, _q(lo, 0))
        p.setBrush(QBrush(g))
        p.drawPath(nk)

        # fade the lower edge into the HUD background
        g = QLinearGradient(0, 1.0, 0, 1.42)
        g.setColorAt(0.0, _ca(bg, 0)); g.setColorAt(1.0, _ca(bg, 255))
        p.setBrush(QBrush(g))
        p.drawRect(QRectF(-1.6, 0.98, 3.2, 0.5))

    def _paint_head(self, p: QPainter, main: QColor, acc: QColor) -> None:
        P = self.p
        nopen = Qt.PenStyle.NoPen

        # back hair + ears -------------------------------------------------
        p.setPen(nopen)
        p.setBrush(self.b_hair_back)
        p.drawPath(self.hair_back)
        p.setBrush(self.b_ear)
        for sx in (-1, 1):
            p.save(); p.translate(sx * 0.80, 0.06)
            p.drawEllipse(QPointF(0, 0), 0.065, 0.115)
            p.restore()

        # face base + sculpting ---------------------------------------------
        p.setBrush(self.b_face)
        p.drawPath(self.face_path)
        p.save()
        p.setClipPath(self.face_path, Qt.ClipOperation.IntersectClip)
        for br in (self.b_side, self.b_jaw, self.b_forehead):
            p.setBrush(br)
            p.drawRect(QRectF(-0.85, -1.0, 1.7, 2.15))
        for br, cx_, cy_, rr in ((self.b_temple_r, 0.74, -0.30, 0.22), (self.b_temple_l, -0.74, -0.30, 0.22),
                                 (self.b_cheek_r, 0.43, 0.33, 0.22), (self.b_cheek_l, -0.43, 0.33, 0.22),
                                 (self.b_bone_l, -0.45, 0.14, 0.18),
                                 (self.b_bag_r, 0.32, 0.07, 0.19), (self.b_bag_l, -0.32, 0.07, 0.19)):
            p.setBrush(br)
            p.drawEllipse(QPointF(cx_, cy_), rr, rr)
        p.restore()

        # features move slightly more than the skull -> a sense of depth
        p.save()
        p.translate(P["gx"] * 0.018, P["gy"] * 0.012)
        self._paint_nose(p)
        for side in (-1, 1):
            self._paint_brow(p, side)
        for side in (-1, 1):
            self._paint_eye(p, side)
        self._paint_mouth(p)
        p.restore()

        # fringe ---------------------------------------------------------
        p.setPen(nopen)
        p.setBrush(self.b_hair_front)
        p.drawPath(self.hair_front)
        p.save()
        p.setClipPath(self.hair_front, Qt.ClipOperation.IntersectClip)
        hl = _mix(self._hair, (255, 232, 215), 0.38)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_q(hl, 62), 0.007, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for sp in self.hair_strands:
            p.drawPath(sp)
        p.restore()

        # rim light in the HUD colour, a warmer fill from the accent -----------
        g = QLinearGradient(-0.8, 0, 0.8, 0)
        g.setColorAt(0.0, _ca(acc, 70)); g.setColorAt(0.42, _ca(acc, 0))
        g.setColorAt(0.62, _ca(main, 0)); g.setColorAt(1.0, _ca(main, 175))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(g), 0.022))
        p.drawPath(self.face_path)

        # slow holographic scan band ------------------------------------------
        busy = self._state in ("THINKING", "PROCESSING")
        period = 3.2 if busy else 7.0
        u = (self.t % period) / period
        sy = -1.0 + u * 2.2
        a = 55 if busy else 20
        g = QLinearGradient(0, sy - 0.08, 0, sy + 0.08)
        g.setColorAt(0.0, _ca(main, 0)); g.setColorAt(0.5, _ca(main, a)); g.setColorAt(1.0, _ca(main, 0))
        p.save()
        p.setClipPath(self.face_path, Qt.ClipOperation.IntersectClip)
        p.setPen(nopen)
        p.setBrush(QBrush(g))
        p.drawRect(QRectF(-0.85, sy - 0.08, 1.7, 0.16))
        p.restore()

    def _paint_nose(self, p: QPainter) -> None:
        lo = self._skin_lo
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.b_nose_r); p.drawRect(QRectF(0.07, -0.06, 0.10, 0.34))
        p.setBrush(self.b_nose_l); p.drawRect(QRectF(-0.17, -0.06, 0.10, 0.34))
        p.setBrush(self.b_tip); p.drawEllipse(QPointF(-0.015, 0.255), 0.085, 0.085)
        for sx in (-1, 1):                                       # alar wings
            p.save(); p.translate(sx * 0.098, 0.318)
            p.setBrush(self.b_ala); p.drawEllipse(QPointF(0, 0), 0.07, 0.05)
            p.restore()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_q(lo, 80), 0.008, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for sx in (-1, 1):
            pp = QPainterPath()
            pp.moveTo(sx * 0.082, 0.262)
            pp.quadTo(sx * 0.150, 0.285, sx * 0.132, 0.342)
            p.drawPath(pp)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(72, 32, 30, 175))                      # nostrils
        for sx in (-1, 1):
            p.save(); p.translate(sx * 0.060, 0.352); p.rotate(sx * 14)
            p.drawEllipse(QPointF(0, 0), 0.030, 0.015)
            p.restore()
        p.setBrush(_q(lo, 62))                                   # shadow under the nose
        p.drawEllipse(QPointF(0.0, 0.392), 0.10, 0.028)

    def _paint_brow(self, p: QPainter, side: int) -> None:
        P = self.p
        raise_ = P["brow_r"] if side > 0 else P["brow_l"]
        raise_ = _clamp(raise_, -1.0, 1.0)
        p.save()
        p.translate(side * 0.32, -0.355 - 0.045 * raise_)
        p.scale(side, 1.0)
        p.rotate(-P["tilt"] * 7.0 + (3.0 * raise_ if (side > 0) else 0.0) * 0.0)
        path = QPainterPath()
        path.moveTo(-0.19, 0.012)
        path.cubicTo(-0.12, -0.030, 0.06, -0.062, 0.23, -0.012)
        path.cubicTo(0.07, -0.030, -0.10, 0.000, -0.19, 0.040)
        path.closeSubpath()
        col = self.brow_color
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_q(col, 232))
        p.drawPath(path)
        p.setPen(QPen(_q(_mix(col, (0, 0, 0), 0.4), 120), 0.0045, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for ln in self.brow_strokes:
            p.drawLine(ln)
        p.restore()

    def _paint_eye(self, p: QPainter, side: int) -> None:
        P = self.p
        gy = P["gy"]
        o = _clamp(P["eye"], 0.0, 1.35) * self._blink
        o *= (1.0 - 0.16 * max(0.0, gy)) * (1.0 + 0.08 * max(0.0, -gy))     # lids follow the gaze
        o = _clamp(o, 0.0, 1.0)
        up = -0.105 * o + 0.030 * (1.0 - o)
        lw = 0.066 - 0.030 * (1.0 - o)

        p.save()
        p.translate(side * 0.32, -0.14)
        p.scale(side, 1.0)                                       # left eye = mirrored right eye

        eye = QPainterPath()
        eye.moveTo(-0.165, 0.012)
        eye.cubicTo(-0.095, up, 0.075, up * 1.08, 0.165, -0.016)
        eye.cubicTo(0.085, lw, -0.085, lw, -0.165, 0.012)
        eye.closeSubpath()

        p.setPen(Qt.PenStyle.NoPen)
        # inner corner (caruncle), under the sclera
        p.setBrush(QColor(224, 138, 138, 200))
        p.drawEllipse(QPointF(-0.150, 0.016), 0.020, 0.014)

        p.save()
        p.setClipPath(eye, Qt.ClipOperation.IntersectClip)
        p.setBrush(self.b_sclera)
        p.drawRect(QRectF(-0.2, -0.12, 0.4, 0.24))

        gl = P["gx"] * side
        ix, iy = gl * 0.052, gy * 0.028 + 0.004
        pr = 0.022 + 0.020 * _clamp(P["pupil"], 0.0, 1.0)
        p.save()
        p.translate(ix, iy)
        p.setBrush(self.b_iris)
        p.drawEllipse(QPointF(0, 0), 0.074, 0.074)
        for ln, lightline in self.iris_lines:
            p.setPen(QPen(QColor(255, 255, 255, 34) if lightline else QColor(0, 0, 0, 52), 0.0035))
            p.drawLine(ln)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(7, 8, 10))
        p.drawEllipse(QPointF(0, 0), pr, pr)
        p.restore()

        # the reflection belongs to the eye, not the iris: it barely follows the gaze
        p.setBrush(QColor(255, 255, 255, 235))
        p.drawEllipse(QPointF(ix * 0.55 - 0.024, iy * 0.55 - 0.030), 0.0145, 0.0145)
        p.setBrush(QColor(255, 255, 255, 120))
        p.drawEllipse(QPointF(ix * 0.55 + 0.028, iy * 0.55 + 0.026), 0.0065, 0.0065)

        p.setBrush(self.b_lidshadow)
        p.drawRect(QRectF(-0.2, -0.12, 0.4, 0.12))
        p.restore()

        # lid line, crease, lashes -------------------------------------------
        P0, P1, P2, P3 = (-0.165, 0.012), (-0.095, up), (0.075, up * 1.08), (0.165, -0.016)
        upper = QPainterPath()
        upper.moveTo(*P0)
        upper.cubicTo(*P1, *P2, *P3)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(30, 18, 16, 235), 0.012, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPath(upper)

        lower = QPainterPath()
        lower.moveTo(*P3)
        lower.cubicTo(0.085, lw, -0.085, lw, *P0)
        p.setPen(QPen(_q(self._skin_lo, 120), 0.006, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPath(lower)

        crease = QPainterPath()
        cy_ = up - 0.046 - 0.026 * o
        crease.moveTo(-0.14, cy_ + 0.030)
        crease.quadTo(0.0, cy_ - 0.018, 0.16, cy_ + 0.022)
        p.setPen(QPen(_q(self._skin_lo, 82), 0.008, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPath(crease)

        p.setPen(QPen(QColor(20, 14, 14, 210), 0.0055, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for k in range(9):
            tt = 0.18 + 0.075 * k
            x, y = _bez(P0, P1, P2, P3, tt)
            x2, y2 = _bez(P0, P1, P2, P3, min(1.0, tt + 0.02))
            tx, ty = x2 - x, y2 - y
            ln_ = math.hypot(tx, ty) or 1.0
            nx, ny = ty / ln_, -tx / ln_
            if ny > 0:
                nx, ny = -nx, -ny
            L = 0.020 + 0.024 * tt
            p.drawLine(QLineF(x, y, x + nx * L + 0.010 * tt, y + ny * L))
        p.restore()

    def _paint_mouth(self, p: QPainter) -> None:
        P = self.p
        o = _clamp(P["open"], 0.0, 1.0)
        w = _clamp(P["wide"], 0.0, 1.0)
        sm = _clamp(P["smile"], -0.3, 1.0)
        hw = 0.185 + 0.095 * w
        y0 = 0.60
        cy = y0 - 0.032 * sm
        oh = o * 0.17
        jaw = oh * 0.55
        ut = y0 - 0.052 - 0.012 * o
        lo = self._skin_lo

        p.setPen(Qt.PenStyle.NoPen)

        # nasolabial folds appear as the cheeks lift
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_q(lo, 22 + 55 * max(0.0, sm)), 0.012, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for sx in (-1, 1):
            f = QPainterPath()
            f.moveTo(sx * 0.15, 0.37)
            f.quadTo(sx * (hw + 0.07), 0.46, sx * (hw + 0.045), cy - 0.01)
            p.drawPath(f)
        p.setPen(Qt.PenStyle.NoPen)

        # chin
        g = QRadialGradient(0, 0.88 + jaw * 0.3, 0.16)
        g.setColorAt(0.0, QColor(255, 236, 226, 52)); g.setColorAt(1.0, QColor(255, 236, 226, 0))
        p.setBrush(QBrush(g))
        p.drawEllipse(QPointF(0, 0.88 + jaw * 0.3), 0.16, 0.16)
        p.setBrush(_q(lo, 46))
        p.drawEllipse(QPointF(0, y0 + oh + 0.108), 0.10, 0.017)

        # interior
        if oh > 0.012:
            cav = QPainterPath()
            cav.moveTo(-hw, cy)
            cav.cubicTo(-hw * 0.5, y0 + 0.006, hw * 0.5, y0 + 0.006, hw, cy)
            cav.cubicTo(hw * 0.5, y0 + oh * 1.33 + 0.006, -hw * 0.5, y0 + oh * 1.33 + 0.006, -hw, cy)
            cav.closeSubpath()
            p.setBrush(QColor(52, 16, 22))
            p.drawPath(cav)
            p.save()
            p.setClipPath(cav, Qt.ClipOperation.IntersectClip)
            th = min(oh * 0.65, 0.055)
            g = QLinearGradient(0, y0, 0, y0 + th)
            g.setColorAt(0.0, QColor(252, 250, 246)); g.setColorAt(1.0, QColor(222, 214, 206))
            p.setBrush(QBrush(g))
            p.drawRoundedRect(QRectF(-hw * 0.78, y0 - 0.004, hw * 1.56, th), 0.012, 0.012)
            p.setBrush(QColor(176, 82, 90))
            p.drawEllipse(QPointF(0, y0 + oh * 0.95), hw * 0.55, max(0.004, oh * 0.38))
            p.restore()

        # upper lip
        up = QPainterPath()
        up.moveTo(-hw, cy)
        up.cubicTo(-hw * 0.62, ut + 0.012, -0.085, ut - 0.004, -0.028, ut)
        up.quadTo(0.0, ut + 0.022, 0.028, ut)
        up.cubicTo(0.085, ut - 0.004, hw * 0.62, ut + 0.012, hw, cy)
        up.cubicTo(hw * 0.5, y0 + 0.006, -hw * 0.5, y0 + 0.006, -hw, cy)
        up.closeSubpath()
        lb = self.lip_base
        g = QLinearGradient(0, ut, 0, y0 + 0.01)
        g.setColorAt(0.0, _q(_mix(lb, (0, 0, 0), 0.10))); g.setColorAt(1.0, _q(_mix(lb, (0, 0, 0), 0.28)))
        p.setBrush(QBrush(g))
        p.drawPath(up)

        # lower lip
        lw_ = QPainterPath()
        lw_.moveTo(-hw, cy)
        lw_.cubicTo(-hw * 0.5, y0 + oh * 1.33 + 0.006, hw * 0.5, y0 + oh * 1.33 + 0.006, hw, cy)
        lw_.cubicTo(hw * 0.62, y0 + oh + 0.100, -hw * 0.62, y0 + oh + 0.100, -hw, cy)
        lw_.closeSubpath()
        g = QLinearGradient(0, y0 + oh, 0, y0 + oh + 0.08)
        g.setColorAt(0.0, _q(_mix(lb, (255, 255, 255), 0.10))); g.setColorAt(1.0, _q(_mix(lb, (255, 255, 255), 0.02)))
        p.setBrush(QBrush(g))
        p.drawPath(lw_)
        p.setBrush(QColor(255, 232, 232, 105))                  # wet highlight
        p.drawEllipse(QPointF(-0.012, y0 + oh + 0.034), 0.07, 0.011)

        # the line between the lips, and the corners
        if oh < 0.03:
            line = QPainterPath()
            line.moveTo(-hw, cy)
            line.cubicTo(-hw * 0.5, y0 + 0.006, hw * 0.5, y0 + 0.006, hw, cy)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(86, 28, 38, 205), 0.0085, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPath(line)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(86, 28, 38, 110))
        for sx in (-1, 1):
            p.drawEllipse(QPointF(sx * hw, cy), 0.011, 0.011)


# ═════════════════════════════════════════════════════════════════════════════
#  voice command parsing (pure function — easy to test, no Qt involved)
# ═════════════════════════════════════════════════════════════════════════════
_HIDE_RE = re.compile(r"\b(hide|disappear|vanish|go away|dismiss)\b")
_HIDE_TARGET_RE = re.compile(r"\b(yourself|your face|the face|face|mini|self|you)\b")
_SHOW_FACE_RE = re.compile(
    r"\b(show|bring)\b.*\b(your face|the face|yourself|mini face)\b|\bcome (back|out)\b|\bappear\b")
_OPEN_WIN_RE = re.compile(
    r"\b(open|show|restore|expand|maximi[sz]e)\b\s+(?:up\s+)?(yourself|the window|your window|the hud|the interface|full ?screen)\b")
_MINIMIZE_RE = re.compile(r"\b(minimi[sz]e|shrink|go small)\b")
_MINIMIZE_TARGET_RE = re.compile(r"\b(yourself|window|self|app|hud|interface|you)\b")
# Screen only: "scan my PC" / "check my computer" mean a health check (pc_health plugin),
# so they must not set off the face's looking animation.
_SCAN_RE = re.compile(
    r"\b(scan|look at|check|what'?s on|what is on|see)\b.*\b(screen|desktop|monitor)\b")

# "my true self", "self driving", "self esteem" are not someone calling the assistant.
_SELF_MODIFIERS = {"my", "your", "his", "her", "our", "their", "true", "real", "inner", "own", "higher",
                   "better", "best", "old", "new", "whole", "very", "authentic", "younger", "former",
                   "past", "future", "second", "other", "same", "one's", "ones"}
_SELF_COMPOUNDS = (r"driving|care|esteem|aware|awareness|help|made|taught|portrait|service|serve|serving|"
                   r"employed|defen[cs]e|control|conscious|confidence|improvement|love|harm|reflection|"
                   r"sufficient|absorbed|cent(?:er|re)d|assessment|evident|interest|destruct\w*|"
                   r"discipline|respect|worth|doubt|sabotage|publish\w*|learning|supervised|attention|"
                   r"directed|isolation|medication|diagnos\w*")


def _normalise(text: str) -> str:
    t = re.sub(r"^\s*(you|user|me)\s*:\s*", "", str(text or ""), flags=re.I)
    t = re.sub(r"[^\w\s'’-]", " ", t.lower())
    return re.sub(r"\s+", " ", t).strip()


def parse_voice_command(text: str, names=("self",)) -> str | None:
    """Map a transcript to one of: 'wake', 'hide', 'show_face', 'open_window',
    'minimize', 'scan_fx' — or None.

    'wake' needs the name used as an address ("hey self", "self, ...", "... self"
    at the very end of a short phrase). A bare "self" in the middle of a
    sentence ("your true self", "self-driving") is deliberately not a wake.
    """
    t = _normalise(text)
    if not t:
        return None
    words = t.split()
    nm = "|".join(re.escape(n.lower()) for n in names if n)
    if nm:
        greet = rf"\b(?:hey|hi|hello|okay|ok|yo|hola)[\s,]+(?:{nm})\b(?![-'’])"
        lead = rf"^(?:{nm})\b(?![-'’])(?!\s+(?:{_SELF_COMPOUNDS})\b)"
        tail = rf"\b(?:{nm})$"
        tail_ok = (len(words) <= 4 and bool(re.search(tail, t))
                   and not (len(words) > 1 and words[-2] in _SELF_MODIFIERS))
        if re.search(greet, t) or re.search(lead, t) or tail_ok:
            # "self hide" / "hey self hide" is a command to the face, not a wake
            rest = re.sub(rf"^(?:(?:hey|hi|hello|okay|ok|yo|hola)\s+)?(?:{nm})\b", "", t).strip()
            if rest and _HIDE_RE.search(rest) and len(rest.split()) <= 3:
                return "hide"
            return "wake"
    if _HIDE_RE.search(t) and (len(words) <= 3 or _HIDE_TARGET_RE.search(t)):
        return "hide"
    if _SHOW_FACE_RE.search(t):
        return "show_face"
    if _OPEN_WIN_RE.search(t):
        return "open_window"
    if _MINIMIZE_RE.search(t) and (len(words) <= 3 or _MINIMIZE_TARGET_RE.search(t)):
        return "minimize"
    if _SCAN_RE.search(t):
        return "scan_fx"
    return None


# ═════════════════════════════════════════════════════════════════════════════
#  watching for apps that open
# ═════════════════════════════════════════════════════════════════════════════
_FRIENDLY = {
    "chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "brave": "Brave", "opera": "Opera",
    "code": "VS Code", "devenv": "Visual Studio", "pycharm64": "PyCharm", "idea64": "IntelliJ",
    "explorer": "File Explorer", "winword": "Word", "excel": "Excel", "powerpnt": "PowerPoint",
    "outlook": "Outlook", "onenote": "OneNote", "spotify": "Spotify", "discord": "Discord",
    "slack": "Slack", "teams": "Teams", "ms-teams": "Teams", "zoom": "Zoom", "notepad": "Notepad",
    "notepad++": "Notepad++", "calc": "Calculator", "windowsterminal": "Terminal",
    "cmd": "Command Prompt", "powershell": "PowerShell", "steam": "Steam", "vlc": "VLC",
    "obs64": "OBS", "telegram": "Telegram", "whatsapp": "WhatsApp", "taskmgr": "Task Manager",
    "mspaint": "Paint", "snippingtool": "Snipping Tool", "photoshop": "Photoshop",
}
_IGNORE_TITLES = {"program manager", "task switching", "windows input experience", "msctfime ui",
                  "default ime", "settings", "microsoft text input application", "search"}
_IGNORE_PROCS = {"textinputhost", "searchhost", "shellexperiencehost", "startmenuexperiencehost",
                 "lockapp", "searchapp", "widgets", "systemsettings"}
_SENSITIVE = re.compile(
    r"password|passkey|1password|bitwarden|keepass|lastpass|dashlane|authenticator|"
    r"\bbank\b|banking|paypal|wallet|incognito|inprivate|private browsing|sign in|log ?in\b|"
    r"credential|\bvpn\b|tax return|payslip",
    re.I)


def _friendly_name(proc: str, title: str = "") -> str:
    stem = (proc or "").lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    if stem == "applicationframehost" and title:
        return title[:40]
    return _FRIENDLY.get(stem, re.sub(r"[_\-]+", " ", stem).title() or "an app")


_WIN_API = None


def _win_api():
    """ctypes bindings with explicit signatures — without them 64-bit handles are truncated."""
    global _WIN_API
    if _WIN_API is not None:
        return _WIN_API
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    u.EnumWindows.restype = wintypes.BOOL
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.IsIconic.argtypes = [wintypes.HWND]
    u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
    u.GetWindow.restype = wintypes.HWND
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.GetForegroundWindow.restype = wintypes.HWND
    dwm = None
    try:
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    except Exception:
        dwm = None
    _WIN_API = (ctypes, wintypes, u, dwm, enum_proc)
    return _WIN_API


class AppWatcher(QObject):
    """Notices when a new application window appears.

    Windows is the first-class target (visible, unowned top-level windows via
    EnumWindows). Elsewhere it is best-effort: wmctrl on Linux if present,
    new GUI-looking processes otherwise.
    """
    opened = pyqtSignal(str, str)          # (app name, window title)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest: dict = {}
        self._names: dict[int, str] = {}
        self._own_pid = os.getpid()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="self-appwatch", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # -- queries (thread-safe) -------------------------------------------------
    def snapshot(self) -> list[tuple[str, str]]:
        with self._lock:
            return [(a, t) for (a, t, _pid) in self._latest.values()]

    def foreground(self) -> tuple[str, str]:
        if _IS_WIN:
            try:
                ctypes, wintypes, u, _dwm, _ep = _win_api()
                hwnd = u.GetForegroundWindow()
                if hwnd:
                    n = u.GetWindowTextLengthW(hwnd)
                    buf = ctypes.create_unicode_buffer(n + 1)
                    u.GetWindowTextW(hwnd, buf, n + 1)
                    pid = wintypes.DWORD()
                    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    return _friendly_name(self._proc_name(int(pid.value)), buf.value), buf.value
            except Exception:
                pass
        snap = self.snapshot()
        return snap[0] if snap else ("", "")

    def describe(self, limit: int = 700) -> str:
        fa, ft = self.foreground()
        parts = []
        if fa or ft:
            parts.append(f"Foreground: {fa} — \"{ft[:80]}\".")
        seen = []
        for a, t in self.snapshot():
            item = f"{a} (\"{t[:60]}\")"
            if item not in seen:
                seen.append(item)
        if seen:
            parts.append("Open windows: " + "; ".join(seen[:12]) + ".")
        return " ".join(parts)[:limit]

    # -- polling ----------------------------------------------------------------
    def _proc_name(self, pid: int) -> str:
        n = self._names.get(pid)
        if n is None:
            try:
                n = psutil.Process(pid).name()
            except Exception:
                n = ""
            self._names[pid] = n
            if len(self._names) > 600:
                self._names.clear()
        return n

    def _poll_windows(self) -> dict:
        ctypes, wintypes, u, dwm, enum_proc = _win_api()
        found: dict = {}

        def cb(hwnd, _lp):
            try:
                if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
                    return True
                n = u.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                if u.GetWindow(hwnd, 4):                    # GW_OWNER: dialogs, popups
                    return True
                ex = u.GetWindowLongW(hwnd, -20)            # GWL_EXSTYLE
                if (ex & 0x80) and not (ex & 0x40000):      # TOOLWINDOW without APPWINDOW
                    return True
                if dwm is not None:                         # cloaked = suspended UWP, other desktops
                    cloaked = wintypes.DWORD(0)
                    if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                        return True
                rc = wintypes.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(rc))
                if (rc.right - rc.left) < 120 or (rc.bottom - rc.top) < 80:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value.strip()
                if not title or title.lower() in _IGNORE_TITLES:
                    return True
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                pid = int(pid.value)
                if pid == self._own_pid:
                    return True
                proc = self._proc_name(pid)
                if proc.lower().rsplit(".", 1)[0] in _IGNORE_PROCS:
                    return True
                found[int(hwnd) if hwnd else 0] = (_friendly_name(proc, title), title, pid)
            except Exception:
                pass
            return True

        u.EnumWindows(enum_proc(cb), 0)
        return found

    def _poll_linux(self) -> dict | None:
        try:
            out = subprocess.run(["wmctrl", "-lp"], capture_output=True, text=True, timeout=2, **_NO_WINDOW)
        except Exception:
            return None
        if out.returncode != 0:
            return None
        found = {}
        for line in out.stdout.splitlines():
            parts = line.split(None, 4)
            if len(parts) < 5:
                continue
            wid, desk, pid, _host, title = parts
            try:
                pid_i = int(pid)
            except ValueError:
                continue
            if desk == "-1" or pid_i == self._own_pid:
                continue
            found[wid] = (_friendly_name(self._proc_name(pid_i), title), title.strip(), pid_i)
        return found

    def _poll_procs(self) -> dict:
        found = {}
        me = None
        try:
            me = psutil.Process().username()
        except Exception:
            pass
        for pr in psutil.process_iter(["pid", "name", "exe", "username", "ppid"]):
            try:
                info = pr.info
                if info["pid"] == self._own_pid or (me and info["username"] != me):
                    continue
                exe = info.get("exe") or ""
                if sys.platform == "darwin":
                    if ".app/Contents/MacOS/" not in exe or "Helper" in exe:
                        continue
                else:
                    if not exe or exe.startswith(("/usr/lib", "/lib", "/sbin", "/usr/sbin")):
                        continue
                name = info.get("name") or ""
                if name.lower().rsplit(".", 1)[0] in _IGNORE_PROCS:
                    continue
                found[info["pid"]] = (_friendly_name(name), name, info["pid"])
            except Exception:
                continue
        return found

    def _poll(self) -> dict:
        if _IS_WIN:
            return self._poll_windows()
        if sys.platform.startswith("linux"):
            r = self._poll_linux()
            if r is not None:
                return r
        return self._poll_procs()

    def _run(self) -> None:
        known: set = set()
        pending: dict = {}
        last_say: dict[str, float] = {}
        first = True
        while not self._stop.is_set():
            try:
                cur = self._poll()
                with self._lock:
                    self._latest = cur
                if first:
                    known, first = set(cur), False
                else:
                    for key, (app, title, _pid) in cur.items():
                        if key in known:
                            continue
                        pending[key] = pending.get(key, 0) + 1
                        if pending[key] < 2:               # must survive two polls: skips splash flicker
                            continue
                        known.add(key)
                        pending.pop(key, None)
                        now = time.time()
                        if now - last_say.get(app, 0.0) < 8.0:
                            continue
                        last_say[app] = now
                        self.opened.emit(app, title)
                    known &= set(cur)
                    pending = {k: v for k, v in pending.items() if k in cur}
            except Exception:
                pass
            self._stop.wait(1.0)


# ═════════════════════════════════════════════════════════════════════════════
#  windows that float on the desktop
# ═════════════════════════════════════════════════════════════════════════════
def _exclude_from_capture(w: QWidget) -> None:
    """Keep the companion out of screenshots (Windows 10 2004+). Best effort."""
    if not _IS_WIN:
        return
    try:
        import ctypes
        ctypes.windll.user32.SetWindowDisplayAffinity(int(w.winId()), 0x11)   # WDA_EXCLUDEFROMCAPTURE
    except Exception:
        pass


_FLOAT_FLAGS = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.NoDropShadowWindowHint)


@_safe_class
class _Bubble(QWidget):
    """A small speech bubble next to the face."""

    def __init__(self, colors):
        super().__init__(None, _FLOAT_FLAGS)
        self.C = colors
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._text = ""
        self._side = 1                     # +1: face is to the right of the bubble
        self._font = QFont("Segoe UI")
        self._font.setPointSizeF(10.0)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._fade_out)
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))
        self._anim.finished.connect(self._after_anim)
        self._fading_out = False

    def show_text(self, text: str, anchor: QRect, secs: float = 4.0) -> None:
        text = (text or "").strip()
        if not text:
            return
        self._text = text
        fm = QFontMetrics(self._font)
        br = fm.boundingRect(0, 0, 250, 0, Qt.TextFlag.TextWordWrap.value, text)
        tail = 9
        w, h = br.width() + 28 + tail, br.height() + 20
        self.resize(w, h)
        scr = (QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()).availableGeometry()
        if anchor.center().x() > scr.center().x():
            x, self._side = anchor.left() - w + 4, 1
        else:
            x, self._side = anchor.right() - 4, -1
        y = int(_clamp(anchor.center().y() - h / 2, scr.top() + 4, scr.bottom() - h - 4))
        self.move(int(_clamp(x, scr.left() + 4, scr.right() - w - 4)), y)
        self._fading_out = False
        self._anim.stop()
        self._anim.setDuration(160)
        self._anim.setStartValue(self.windowOpacity() if self.isVisible() else 0.0)
        self._anim.setEndValue(1.0)
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
            _exclude_from_capture(self)
        self._anim.start()
        self._hide_timer.start(int(max(1.0, secs) * 1000))
        self.update()

    def dismiss(self) -> None:
        self._hide_timer.stop()
        self._anim.stop()
        self.hide()

    def _fade_out(self) -> None:
        self._fading_out = True
        self._anim.stop()
        self._anim.setDuration(260)
        self._anim.setStartValue(self.windowOpacity())
        self._anim.setEndValue(0.0)
        self._anim.start()

    def _after_anim(self) -> None:
        if self._fading_out:
            self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        tail = 9
        body = QRectF(tail if self._side < 0 else 0, 0, self.width() - tail, self.height())
        path = QPainterPath()
        path.addRoundedRect(body.adjusted(1, 1, -1, -1), 12, 12)
        ty = self.height() / 2
        if self._side > 0:
            path.moveTo(body.right() - 1, ty - 6); path.lineTo(self.width() - 1, ty); path.lineTo(body.right() - 1, ty + 6)
        else:
            path.moveTo(body.left() + 1, ty - 6); path.lineTo(1, ty); path.lineTo(body.left() + 1, ty + 6)
        p.setPen(QPen(_ca(QColor(self.C.PRI), 170), 1.2))
        p.setBrush(_ca(QColor(self.C.BG), 238))
        p.drawPath(path)
        p.setFont(self._font)
        p.setPen(QColor(self.C.WHITE))
        opt = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        opt.setWrapMode(QTextOption.WrapMode.WordWrap)
        p.drawText(body.adjusted(14, 8, -12, -8), self._text, opt)
        p.end()


@_safe_class
class _Genie(QWidget):
    """The window shrinking into the orb (or the orb growing into the window)."""

    def __init__(self, pm: QPixmap | None, a: QRect, b: QRect, to_orb: bool, ring, on_done):
        super().__init__(None, _FLOAT_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._pm, self._a, self._b = pm, QRectF(a), QRectF(b)
        self._to_orb, self._ring, self._done = to_orb, QColor(ring), on_done
        self._prog = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(470)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.InOutCubic))
        self._anim.valueChanged.connect(self._set)
        self._anim.finished.connect(self._finish)

    def run(self) -> None:
        self._set(0.0)
        self.show()
        self._anim.start()

    def _set(self, v) -> None:
        v = float(v)
        self._prog = v
        a, b = self._a, self._b
        r = QRectF(_lerp(a.x(), b.x(), v), _lerp(a.y(), b.y(), v),
                   max(8.0, _lerp(a.width(), b.width(), v)), max(8.0, _lerp(a.height(), b.height(), v)))
        self.setGeometry(r.toRect())
        self.update()

    def _finish(self) -> None:
        try:
            self._done()
        finally:
            QTimer.singleShot(90, self.close)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        rf = self._prog if self._to_orb else 1.0 - self._prog          # 1.0 == fully an orb
        radius = _lerp(10.0, min(w, h) / 2.0, _smooth(0.30, 1.0, rf))
        path = QPainterPath()
        path.addRoundedRect(QRectF(1, 1, w - 2, h - 2), radius, radius)
        p.setClipPath(path)
        if self._pm is not None and not self._pm.isNull():
            p.drawPixmap(QRectF(0, 0, w, h), self._pm, QRectF(self._pm.rect()))
        else:
            p.fillRect(QRectF(0, 0, w, h), QColor(0, 12, 20))
        p.fillRect(QRectF(0, 0, w, h), _ca(self._ring, 150 * _smooth(0.4, 1.0, rf)))
        p.setClipping(False)
        p.setPen(QPen(_ca(self._ring, 190), 2.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


@_safe_class
class MiniFace(QWidget):
    """The little face on the desktop."""

    clicked = pyqtSignal()
    menu_requested = pyqtSignal(QPoint)
    drag_finished = pyqtSignal(QPoint)

    _PAD = 22

    def __init__(self, avatar_provider, hud, colors, size: int = 112):
        super().__init__(None, _FLOAT_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.C = colors
        self._hud = hud
        self._provider = avatar_provider
        self._own = RealisticAvatar()
        self._size = int(size)
        self.resize(self._size + 2 * self._PAD, self._size + 2 * self._PAD)

        self._t0 = time.time()
        self._last = time.time()
        self._pop = 1.0
        self._scan = 0.0
        self._scanning = False
        self._hover = False
        self._press = None
        self._drag_from = None
        self._dragged = False
        self.follow_cursor = True
        self._anims: list = []

        self._tick_t = QTimer(self)
        self._tick_t.timeout.connect(self._tick)

    # -- geometry ---------------------------------------------------------------
    def orb_rect(self) -> QRect:
        tl = self.mapToGlobal(QPoint(self._PAD, self._PAD))
        return QRect(tl.x(), tl.y(), self._size, self._size)

    def set_orb_size(self, size: int) -> None:
        self._size = int(_clamp(size, 72, 220))
        self.resize(self._size + 2 * self._PAD, self._size + 2 * self._PAD)

    def default_pos(self) -> QPoint:
        scr = QGuiApplication.primaryScreen().availableGeometry()
        return QPoint(scr.right() - self.width() - 12, scr.bottom() - self.height() - 12)

    def clamp_pos(self, pos: QPoint) -> QPoint:
        scr = (QGuiApplication.screenAt(pos + QPoint(self.width() // 2, self.height() // 2))
               or QGuiApplication.primaryScreen()).availableGeometry()
        m = self._PAD - 6
        return QPoint(int(_clamp(pos.x(), scr.left() - m, scr.right() - self.width() + m)),
                      int(_clamp(pos.y(), scr.top() - m, scr.bottom() - self.height() + m)))

    def avatar(self):
        return self._provider(self)

    def set_scanning(self, on: bool) -> None:
        self._scanning = bool(on)

    # -- animation ----------------------------------------------------------------
    def _run_anim(self, a: QVariantAnimation) -> None:
        self._anims = [x for x in self._anims if x.state() != QVariantAnimation.State.Stopped]
        self._anims.append(a)
        a.start()

    def _mk(self, start, end, ms, curve, slot, finished=None) -> QVariantAnimation:
        a = QVariantAnimation(self)
        a.setStartValue(start); a.setEndValue(end); a.setDuration(ms)
        a.setEasingCurve(QEasingCurve(curve))
        a.valueChanged.connect(slot)
        if finished is not None:
            a.finished.connect(finished)
        return a

    def _set_pop(self, v) -> None:
        self._pop = float(v)
        self.update()

    def show_animated(self, pos: QPoint, origin: QPoint | None = None) -> None:
        for a in self._anims:
            a.stop()
        self._anims = []
        final = self.clamp_pos(pos)
        self._pop = 0.0
        self.setWindowOpacity(0.0)
        self.move(origin if origin is not None else final)
        self.show()
        _exclude_from_capture(self)
        self._tick_t.start(33)
        self._run_anim(self._mk(0.0, 1.0, 560, QEasingCurve.Type.OutBack, self._set_pop))
        self._run_anim(self._mk(0.0, 1.0, 240, QEasingCurve.Type.OutQuad, lambda v: self.setWindowOpacity(float(v))))
        if origin is not None:
            self._run_anim(self._mk(origin, final, 520, QEasingCurve.Type.OutCubic, self.move))
        _log(f"mini face shown at {final.x()},{final.y()} size {self.width()}x{self.height()}")
        QTimer.singleShot(1200, self._ensure_visible)

    def _ensure_visible(self) -> None:
        """If an animation did not run, do not leave the face at zero size / zero opacity."""
        if self.isVisible() and (self._pop < 0.95 or self.windowOpacity() < 0.95):
            _log("mini face animation did not finish — forcing it visible")
            self._pop = 1.0
            self.setWindowOpacity(1.0)
            self.update()

    def hide_animated(self, on_done=None) -> None:
        if not self.isVisible():
            if on_done:
                on_done()
            return
        for a in self._anims:
            a.stop()
        self._anims = []
        scr = (QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()).availableGeometry()
        here = self.pos()
        c = self.geometry().center()
        dx = (scr.right() - c.x()) < (c.x() - scr.left())                 # nearer to the right edge?
        target = QPoint(here.x() + (50 if dx else -50), here.y())

        def done():
            self.hide()
            self._tick_t.stop()
            self._pop = 1.0
            self.setWindowOpacity(1.0)
            self.move(here)
            if on_done:
                on_done()

        self._run_anim(self._mk(1.0, 0.0, 320, QEasingCurve.Type.InBack, self._set_pop, done))
        self._run_anim(self._mk(1.0, 0.0, 300, QEasingCurve.Type.InQuad, lambda v: self.setWindowOpacity(float(v))))
        self._run_anim(self._mk(here, target, 320, QEasingCurve.Type.InCubic, self.move))

    def hide_now(self) -> None:
        for a in self._anims:
            a.stop()
        self._anims = []
        self._tick_t.stop()
        self.hide()
        self._pop = 1.0
        self.setWindowOpacity(1.0)

    def _tick(self) -> None:
        now = time.time()
        dt = now - self._last
        self._last = now
        try:
            av = self.avatar()
            if av is self._own:                                   # nobody else is stepping it
                self._own.step(dt, getattr(self._hud, "_amp_disp", 0.0),
                               speaking=bool(getattr(self._hud, "speaking", False)),
                               muted=bool(getattr(self._hud, "muted", False)),
                               state=str(getattr(self._hud, "state", "")))
            if hasattr(av, "follow"):
                if self.follow_cursor and not self._dragged:
                    c = self.orb_rect().center()
                    g = QCursor.pos()
                    scr = (QGuiApplication.screenAt(c) or QGuiApplication.primaryScreen()).geometry()
                    av.follow((g.x() - c.x()) / max(200.0, scr.width() * 0.30),
                              (g.y() - c.y()) / max(150.0, scr.height() * 0.30))
                else:
                    av.clear_follow()
        except Exception:
            pass
        tgt = 1.0 if self._scanning else 0.0
        self._scan += (tgt - self._scan) * min(1.0, dt * 6.0)
        self.update()

    # -- paint ------------------------------------------------------------------
    def _ring_color(self) -> QColor:
        h, C = self._hud, self.C
        st = str(getattr(h, "state", "")).upper()
        if getattr(h, "muted", False):
            return QColor(C.MUTED_C)
        if getattr(h, "speaking", False):
            return QColor(C.ACC)
        if st in ("THINKING", "PROCESSING"):
            return QColor(C.ACC2)
        if st == "LISTENING":
            return QColor(C.GREEN)
        return QColor(C.PRI)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        C = self.C
        t = time.time() - self._t0
        W, H = self.width(), self.height()
        bob = math.sin(t * 1.6) * 2.0
        c = QPointF(W / 2.0, H / 2.0 + bob)
        R = (self._size / 2.0) * max(0.0, self._pop)
        if R < 1.0:
            p.end()
            return
        ring = self._ring_color()
        main, acc, bg = QColor(C.PRI), ring, QColor(C.BG)

        # glow
        g = QRadialGradient(c, R + self._PAD)
        g.setColorAt(0.70, _ca(ring, 78)); g.setColorAt(1.0, _ca(ring, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(g))
        p.drawEllipse(c, R + self._PAD, R + self._PAD)

        # face, clipped to the orb
        clip = QPainterPath()
        clip.addEllipse(c, R, R)
        p.save()
        p.setClipPath(clip)
        g = QRadialGradient(c, R)
        g.setColorAt(0.0, QColor(10, 30, 40)); g.setColorAt(1.0, QColor(0, 8, 12))
        p.fillPath(clip, QBrush(g))
        av = self.avatar()
        k, yoff = getattr(av, "MINI", (0.80, 0.0))
        r = R * k
        try:
            av.paint(p, c.x(), c.y() - yoff * r, r, main, acc, bg)
        except Exception:
            pass
        g = QRadialGradient(c, R)                                          # vignette
        g.setColorAt(0.62, QColor(0, 0, 0, 0)); g.setColorAt(1.0, QColor(0, 6, 10, 150))
        p.fillPath(clip, QBrush(g))
        if self._scan > 0.02:                                              # scan line sweeping the face
            sy = c.y() - R + ((t * 0.9) % 1.0) * 2 * R
            lg = QLinearGradient(0, sy - 12, 0, sy + 12)
            lg.setColorAt(0.0, _ca(ring, 0)); lg.setColorAt(0.5, _ca(ring, 150 * self._scan)); lg.setColorAt(1.0, _ca(ring, 0))
            p.fillRect(QRectF(c.x() - R, sy - 12, 2 * R, 24), QBrush(lg))
        p.restore()

        # ring
        hov = 1.0 if self._hover else 0.0
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(_ca(ring, 170 + 60 * hov), 2.6))
        p.drawEllipse(c, R, R)
        if self._scan > 0.02:
            cg = QConicalGradient(c, -(t * 240.0) % 360.0)
            cg.setColorAt(0.0, _ca(ring, 255 * self._scan)); cg.setColorAt(0.35, _ca(ring, 0)); cg.setColorAt(1.0, _ca(ring, 255 * self._scan))
            p.setPen(QPen(QBrush(cg), 4.2))
            p.drawEllipse(c, R + 5, R + 5)
            b, L = R + 11, 11                                              # viewfinder brackets
            p.setPen(QPen(_ca(ring, 150 + 90 * math.sin(t * 7.0)), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            for sx in (-1, 1):
                for sy_ in (-1, 1):
                    x0, y0 = c.x() + sx * b, c.y() + sy_ * b
                    p.drawLine(QPointF(x0, y0), QPointF(x0 - sx * L, y0))
                    p.drawLine(QPointF(x0, y0), QPointF(x0, y0 - sy_ * L))
        # glass highlight
        p.setPen(QPen(QColor(255, 255, 255, 46), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(QRectF(c.x() - R + 6, c.y() - R + 6, 2 * R - 12, 2 * R - 12), 110 * 16, 55 * 16)
        p.end()

    # -- mouse ------------------------------------------------------------------
    def _inside_orb(self, pos) -> bool:
        c = QPointF(self.width() / 2.0, self.height() / 2.0)
        return math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self._size / 2.0 + 6

    def enterEvent(self, e):
        self._hover = True
        try:
            av = self.avatar()
            if hasattr(av, "emote"):
                av.emote("smile", 1.2)
        except Exception:
            pass

    def leaveEvent(self, e):
        self._hover = False

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._inside_orb(e.position()):
            self._press = e.globalPosition().toPoint()
            self._drag_from = self.pos()
            self._dragged = False
        elif e.button() == Qt.MouseButton.RightButton and self._inside_orb(e.position()):
            self.menu_requested.emit(e.globalPosition().toPoint())

    def mouseMoveEvent(self, e):
        if self._press is not None and (e.buttons() & Qt.MouseButton.LeftButton):
            d = e.globalPosition().toPoint() - self._press
            if self._dragged or abs(d.x()) + abs(d.y()) > 5:
                self._dragged = True
                self.move(self.clamp_pos(self._drag_from + d))

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton or self._press is None:
            return
        was_drag, self._press = self._dragged, None
        self._dragged = False
        if was_drag:
            self.drag_finished.emit(self._snap())
        else:
            self.clicked.emit()

    def _snap(self) -> QPoint:
        """Settle against a screen edge if released within reach of one."""
        pos = self.pos()
        scr = (QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()).availableGeometry()
        snap = 34
        x, y = pos.x(), pos.y()
        m = 12
        if abs(x - (scr.left() - 0)) < snap + self._PAD:
            x = scr.left() + m - self._PAD + 10
        elif abs((x + self.width()) - scr.right()) < snap + self._PAD:
            x = scr.right() - self.width() - m + self._PAD - 10
        if abs(y - scr.top()) < snap + self._PAD:
            y = scr.top() + m - self._PAD + 10
        elif abs((y + self.height()) - scr.bottom()) < snap + self._PAD:
            y = scr.bottom() - self.height() - m + self._PAD - 10
        dest = self.clamp_pos(QPoint(x, y))
        self._run_anim(self._mk(pos, dest, 220, QEasingCurve.Type.OutCubic, self.move))
        return dest


# ═════════════════════════════════════════════════════════════════════════════
#  3.  THE CONTROLLER
# ═════════════════════════════════════════════════════════════════════════════
_DEFAULTS = {
    "enabled": True,
    "minimize_to_face": True,     # minimising the window shrinks it into the face
    "react_to_apps": True,        # the face notices apps opening
    "scan_on_app_open": True,     # ...and looks at the screen when they do
    "follow_cursor": True,
    "tray": True,
    "size": 112,
    "pos": None,
    "drowsy_after_s": 180,
    "skin": "light",              # fair | light | medium | tan | deep
    "hello_done": False,
}

_WAKE_LINES = ("Yes?", "I'm here.", "Listening.", "Go ahead.", "Right here.")
_OPEN_LINES = ("{a} just opened.", "Spotted {a}.", "{a} is up.", "Looking at {a}.")


@_safe_class
class Companion(QObject):
    """Owns the mini face, the tray icon, the app watcher and the scan logic.

    Thread-safe entry points (safe to call from any thread):
        notify_wake()            the wake word was heard
        feed_transcript(text)    anything the user said or typed
        say(text, secs)          put a line in the bubble
        scan(reason)             look at the screen now

    Set `on_scan = fn(jpeg_bytes, context_text, reason) -> str | None` to
    receive the screenshot yourself. If unset, a text request is sent through
    the window's on_text_command so the assistant's own screen tool handles it.
    """

    _wake_sig = pyqtSignal()
    _text_sig = pyqtSignal(str)
    _say_sig = pyqtSignal(str, float)
    _scan_sig = pyqtSignal(str)
    _scan_done_sig = pyqtSignal(str)

    def __init__(self, window, hud, colors, config_dir, assistant_name: str = "SELF"):
        super().__init__(window)
        self.win = window
        self.hud = hud
        self.C = colors
        self._cfg_file = Path(config_dir) / "companion.json"
        self.s = dict(_DEFAULTS)
        self._load()
        self._name = (assistant_name or "SELF").strip()
        self.on_scan = None

        self.mini: MiniFace | None = None
        self.bubble: _Bubble | None = None
        self.tray: QSystemTrayIcon | None = None
        self.watcher: AppWatcher | None = None

        self.hidden_by_user = False       # told to hide: stays out of the way until woken
        self._face_auto = False           # face was raised by a minimise (goes away when the window returns)
        self._busy_genie = False
        self._genie = None
        self._last_min_try = 0.0
        self._last_activity = time.time()
        self._scan_busy = False
        self._scan_started = 0.0
        self._last_auto_scan = 0.0
        self._started = False
        # What worker threads (the assistant's tool call) may read instead of touching widgets.
        # Refreshed on the Qt thread — see _publish().
        self._snap = {"face": False, "main": True}

        self._wake_sig.connect(self._on_wake)
        self._text_sig.connect(self._on_text)
        self._say_sig.connect(self._say)
        self._scan_sig.connect(self._scan_manual)
        self._scan_done_sig.connect(self._on_scan_done)

    # ── settings ───────────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            data = json.loads(self._cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.s.update({k: v for k, v in data.items() if k in _DEFAULTS})
        except Exception:
            pass

    def _save(self) -> None:
        try:
            self._cfg_file.parent.mkdir(parents=True, exist_ok=True)
            self._cfg_file.write_text(json.dumps(self.s, indent=2), encoding="utf-8")
        except Exception:
            pass

    @property
    def names(self) -> tuple:
        n = {"self"}
        if self._name:
            n.add(self._name.lower())
        return tuple(sorted(n))

    def set_name(self, name: str) -> None:
        self._name = (name or "SELF").strip()

    # ── lifecycle ───────────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._started or not self.s.get("enabled", True):
            return
        self._started = True
        _log("companion starting")
        self.mini = MiniFace(self._avatar_for, self.hud, self.C, int(self.s.get("size", 112)))
        self.mini._own = RealisticAvatar(skin=self.s.get("skin", "light"))
        self.mini.follow_cursor = bool(self.s.get("follow_cursor", True))
        self.mini.clicked.connect(self.restore_main)
        self.mini.menu_requested.connect(self._show_menu)
        self.mini.drag_finished.connect(self._remember_pos)
        self.bubble = _Bubble(self.C)
        if self.s.get("tray", True):
            self._build_tray()
        self.watcher = AppWatcher(self)
        self.watcher.opened.connect(self._on_app_opened)
        self.watcher.start()
        self._idle_t = QTimer(self)
        self._idle_t.timeout.connect(self._idle_tick)
        self._idle_t.start(1000)
        self._publish()
        _log(f"companion started (tray={'yes' if self.tray else 'no'})")
        if not self.s.get("hello_done"):                  # first run: prove the face can appear
            QTimer.singleShot(1500, self._hello)

    def _hello(self) -> None:
        self.s["hello_done"] = True
        self._save()
        if self.face_visible() or self.hidden_by_user:
            return
        _log("first-run hello")
        self.show_face(woke=True)
        self._say("SELF Face is on. Minimize the window to see me shrink down here.", 6.0)
        QTimer.singleShot(7500, lambda: (self.hide_face(user=False) if not self._face_auto else None))

    def shutdown(self) -> None:
        try:
            if self.watcher:
                self.watcher.stop()
            if self.tray:
                self.tray.hide()
            if self.mini:
                self.mini.hide_now()
            if self.bubble:
                self.bubble.dismiss()
        except Exception:
            pass

    # the face paints the HUD's avatar when it is ours, so lip-sync is identical
    def _avatar_for(self, mini: MiniFace):
        av = getattr(self.hud, "_avatar", None)
        if isinstance(av, RealisticAvatar) and getattr(self.hud, "hud_style", "face") == "face":
            return av
        return mini._own

    # ── thread-safe API ──────────────────────────────────────────────────────────
    def notify_wake(self) -> None:
        self._wake_sig.emit()

    def feed_transcript(self, text: str) -> None:
        if text:
            self._text_sig.emit(str(text))

    def say(self, text: str, secs: float = 4.0) -> None:
        self._say_sig.emit(str(text), float(secs))

    def scan(self, reason: str = "manual") -> None:
        self._scan_sig.emit(reason)

    # ── main window <-> face ───────────────────────────────────────────────────────
    def main_visible(self) -> bool:
        w = self.win
        return bool(w.isVisible() and not w.isMinimized())

    def face_visible(self) -> bool:
        return bool(self.mini and self.mini.isVisible())

    def _publish(self) -> None:
        """Qt thread only: copy the visibility of the window and the face into plain values."""
        self._snap = {"face": self.face_visible(), "main": self.main_visible()}

    def snapshot_state(self) -> dict:
        """Safe from any thread: last published {'face': bool, 'main': bool} (at most ~1 s old)."""
        return dict(self._snap)

    def on_main_minimized(self) -> None:
        """Called when the window is minimised."""
        why = ("not started" if not self._started else "already animating" if self._busy_genie
               else "face was hidden by the user" if self.hidden_by_user
               else "minimize_to_face is off" if not self.s.get("minimize_to_face", True) else "")
        _log("minimised -> " + (f"ignored ({why})" if why else "shrinking into the face"))
        self._last_min_try = time.time()
        if why or self.mini is None:
            return
        self._busy_genie = True
        try:
            pm = self.win.grab()
            if pm.width() > 1100:
                pm = pm.scaledToWidth(1100, Qt.TransformationMode.SmoothTransformation)
            geo = self.win.normalGeometry()
        except Exception:
            _log("grab failed: " + traceback.format_exc())
            pm, geo = None, self.win.geometry()
        pos = self.mini.clamp_pos(self._saved_pos())
        dest = QRect(pos.x() + MiniFace._PAD, pos.y() + MiniFace._PAD, self.mini._size, self.mini._size)
        QTimer.singleShot(0, lambda: self._begin_minimize(pm, geo, dest, pos))

    def _begin_minimize(self, pm, geo: QRect, dest: QRect, pos: QPoint) -> None:
        state = {"done": False}

        def done():
            if state["done"]:
                return
            state["done"] = True
            self._busy_genie = False
            self._face_auto = True
            self.hidden_by_user = False
            _log("shrink finished -> showing the face")
            self.mini.show_animated(pos)
            self._after_face_shown("minimized")

        try:
            g = _Genie(pm, geo, dest, True, QColor(self.C.PRI), done)
            self._genie = g
            self.win.hide()
            g.run()
            QTimer.singleShot(1500, done)        # if the animation never reports back, show the face anyway
        except Exception:
            _log("shrink failed: " + traceback.format_exc())
            done()

    def restore_main(self) -> None:
        """Bring the full window back — expanding out of the face if it is showing."""
        _log("restore requested")
        w = self.win
        if self.main_visible():
            w.raise_(); w.activateWindow()
            return
        self._note_activity()
        if not (self.face_visible() and not self._busy_genie):
            self._show_main()
            return
        state = {"done": False}

        def done():
            if state["done"]:
                return
            state["done"] = True
            self._busy_genie = False
            self._show_main()

        self._busy_genie = True
        try:
            try:
                pm = w.grab()
                if pm.width() > 1100:
                    pm = pm.scaledToWidth(1100, Qt.TransformationMode.SmoothTransformation)
            except Exception:
                pm = None
            geo = w.normalGeometry()
            orb = self.mini.orb_rect()
            self.mini.hide_now()
            self.bubble.dismiss()
            g = _Genie(pm, orb, geo, False, QColor(self.C.PRI), done)
            self._genie = g
            g.run()
            QTimer.singleShot(1500, done)
        except Exception:
            _log("restore animation failed: " + traceback.format_exc())
            done()

    def _show_main(self) -> None:
        w = self.win
        w.showNormal()
        w.raise_()
        w.activateWindow()
        self._update_tray()
        self._publish()

    def on_main_shown(self) -> None:
        """Window became visible by some other route: the face steps aside."""
        if self._started and self._face_auto and self.face_visible() and not self._busy_genie:
            self.mini.hide_now()
            self.bubble.dismiss()
            self._face_auto = False
            try:
                av = self.mini.avatar()
                if hasattr(av, "clear_follow"):
                    av.clear_follow()
            except Exception:
                pass
        self._update_tray()

    # ── showing / hiding the face ─────────────────────────────────────────────────
    def _saved_pos(self) -> QPoint:
        p = self.s.get("pos")
        if isinstance(p, (list, tuple)) and len(p) == 2:
            try:
                return QPoint(int(p[0]), int(p[1]))
            except Exception:
                pass
        return self.mini.default_pos()

    def _remember_pos(self, pos: QPoint) -> None:
        self.s["pos"] = [pos.x(), pos.y()]
        self._save()

    def show_face(self, woke: bool = False) -> None:
        if not self._started:
            return
        self.hidden_by_user = False
        if not self.face_visible():
            if not woke:
                self._face_auto = False        # asked for explicitly: it stays until told otherwise
            self.mini.show_animated(self._saved_pos(), origin=None)
        self._after_face_shown("woke" if woke else "shown")

    def hide_face(self, user: bool = True) -> None:
        if not self._started:
            return
        if user:
            self.hidden_by_user = True
        self.bubble.dismiss()
        try:
            av = self.mini.avatar()
            if hasattr(av, "clear_follow"):
                av.clear_follow()
        except Exception:
            pass
        self.mini.hide_animated()
        self._update_tray()

    def _after_face_shown(self, why: str) -> None:
        self._note_activity()
        self._update_tray()
        self._publish()
        av = self.mini.avatar()
        if why == "woke" and hasattr(av, "emote"):
            av.emote("alert", 1.3)
        elif hasattr(av, "emote"):
            av.emote("smile", 1.6)

    def _idle_tick(self) -> None:
        try:
            self._publish()
            w = self.win
            if (self.s.get("minimize_to_face", True) and not self._busy_genie and not self.hidden_by_user
                    and w.isVisible() and w.isMinimized() and not self.face_visible()
                    and time.time() - self._last_min_try > 3.0):
                _log("poll: window is minimised but no face yet — starting the shrink")
                self.on_main_minimized()
            if not self.face_visible():
                return
            av = self.mini.avatar()
            busy = (getattr(self.hud, "speaking", False)
                    or str(getattr(self.hud, "state", "")).upper() in ("THINKING", "PROCESSING", "SPEAKING"))
            if busy:
                self._note_activity()
            idle = time.time() - self._last_activity
            target = 1.0 if idle > float(self.s.get("drowsy_after_s", 180)) else 0.0
            if hasattr(av, "drowsy"):
                av.drowsy += (target - av.drowsy) * 0.25
        except Exception:
            pass

    def _note_activity(self) -> None:
        self._last_activity = time.time()
        try:
            if self.mini:
                av = self.mini.avatar()
                if hasattr(av, "drowsy"):
                    av.drowsy = 0.0
        except Exception:
            pass

    # ── bubble ────────────────────────────────────────────────────────────────────
    def _say(self, text: str, secs: float = 4.0) -> None:
        if self.face_visible() and self.bubble:
            self.bubble.show_text(text, self.mini.orb_rect(), secs)

    # ── voice ────────────────────────────────────────────────────────────────────
    def _on_wake(self) -> None:
        self._note_activity()
        if self.main_visible() and not self.face_visible():
            return                                   # the main window is up; the backend handles it
        if not self.face_visible():
            self.show_face(woke=True)
        else:
            self.hidden_by_user = False
            self._after_face_shown("woke")
        self._say(random.choice(_WAKE_LINES), 2.6)

    def _on_text(self, text: str) -> None:
        cmd = parse_voice_command(text, self.names)
        if cmd is None:
            return
        self._note_activity()
        if cmd == "wake":
            self._on_wake()
        elif cmd == "hide":
            if self.face_visible():
                self._say("Okay — say “Hey Self” when you need me.", 2.2)
                QTimer.singleShot(1400, lambda: self.hide_face(user=True))
        elif cmd == "show_face":
            self.show_face()
            self._say(random.choice(_WAKE_LINES), 2.4)
        elif cmd == "open_window":
            self.restore_main()
        elif cmd == "minimize":
            if self.main_visible():
                self.win.showMinimized()
        elif cmd == "scan_fx":
            # the backend's own screen tool does the looking; the face just shows it is looking
            if self.face_visible():
                self.mini.set_scanning(True)
                av = self.mini.avatar()
                if hasattr(av, "emote"):
                    av.emote("focus", 2.4)
                QTimer.singleShot(2400, lambda: self.mini.set_scanning(False))

    # ── apps opening + scanning ──────────────────────────────────────────────────────
    def _present(self) -> bool:
        """Is the assistant 'out'? Hidden means quiet: no reacting, no scanning."""
        return self.face_visible() or self.main_visible()

    def _on_app_opened(self, app: str, title: str) -> None:
        try:
            if not self.s.get("react_to_apps", True) or not self._present() or self._busy_genie:
                return
            self._note_activity()
            if self.face_visible():
                av = self.mini.avatar()
                c = self.mini.orb_rect().center()
                scr = (QGuiApplication.screenAt(c) or QGuiApplication.primaryScreen()).geometry()
                if hasattr(av, "glance"):
                    av.glance(_clamp((scr.center().x() - c.x()) / (scr.width() / 2.0), -1, 1),
                              _clamp((scr.center().y() - c.y()) / (scr.height() / 2.0), -1, 1) * 0.8, 1.6)
                if hasattr(av, "emote"):
                    av.emote("alert", 1.4)
                self._say(random.choice(_OPEN_LINES).format(a=app), 3.2)
            if self.s.get("scan_on_app_open", True):
                QTimer.singleShot(1800, lambda: self._scan_run(f"{app} opened", auto=True))
        except Exception:
            pass

    def _scan_manual(self, reason: str) -> None:
        self._scan_run(reason or "manual", auto=False)

    def _scan_run(self, reason: str, auto: bool) -> None:
        now = time.time()
        if self._scan_busy and now - self._scan_started < 25:
            return
        if auto:
            if not self._present() or now - self._last_auto_scan < 20:
                return
            fa, ft = self.watcher.foreground() if self.watcher else ("", "")
            if _SENSITIVE.search(f"{fa} {ft}"):
                self._say("Skipping this one — it looks private.", 3.0)
                return
            self._last_auto_scan = now
        self._scan_busy, self._scan_started = True, now
        self._note_activity()
        if self.face_visible():
            self.mini.set_scanning(True)
            av = self.mini.avatar()
            if hasattr(av, "emote"):
                av.emote("focus", 2.4)
            self._say("Scanning the screen…", 2.6)
        QTimer.singleShot(280, lambda: self._scan_capture(reason))

    def _grab_jpeg(self, max_w: int = 1600, quality: int = 72) -> bytes | None:
        try:
            scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            pm = scr.grabWindow(0)
            if pm.isNull():
                return None
            img = pm.toImage()
            if img.width() > max_w:
                img = img.scaledToWidth(max_w, Qt.TransformationMode.SmoothTransformation)
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            img.save(buf, "JPEG", quality)
            buf.close()
            return bytes(ba)
        except Exception:
            return None

    def _scan_capture(self, reason: str) -> None:
        jpeg = self._grab_jpeg()
        ctx = self.watcher.describe() if self.watcher else ""
        if jpeg and self.main_visible():
            try:
                self.win._camera_sig.emit(jpeg)          # the existing small preview overlay
            except Exception:
                pass

        def work():
            reply = ""
            try:
                cb = self.on_scan
                if cb is not None:
                    reply = cb(jpeg, ctx, reason) or ""
                else:
                    cmd = getattr(self.win, "on_text_command", None)
                    if cmd is not None:
                        try:
                            self.win._log_sig.emit(f"SYS: Screen scan ({reason}).")
                        except Exception:
                            pass
                        cmd("Look at my screen right now and tell me briefly what you see. "
                            f"(Trigger: {reason}.) {ctx}")
            except Exception as e:                         # noqa: BLE001
                try:
                    self.win._log_sig.emit(f"ERR: Screen scan failed — {e}")
                except Exception:
                    pass
            self._scan_done_sig.emit(str(reply))

        threading.Thread(target=work, name="self-scan", daemon=True).start()

    def _on_scan_done(self, reply: str) -> None:
        def finish():
            self._scan_busy = False
            if self.mini:
                self.mini.set_scanning(False)
            if reply:
                self._say(reply[:170], 6.5)
        wait = max(0.0, 1.6 - (time.time() - self._scan_started))
        QTimer.singleShot(int(wait * 1000), finish)

    # ── menu & tray ────────────────────────────────────────────────────────────────
    def _style_menu(self, m: QMenu) -> None:
        C = self.C
        m.setStyleSheet(
            f"QMenu {{ background: {C.PANEL}; color: {C.TEXT}; border: 1px solid {C.BORDER_B}; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 22px 6px 14px; }}"
            f"QMenu::item:selected {{ background: {C.BORDER}; color: {C.WHITE}; }}"
            f"QMenu::separator {{ height: 1px; background: {C.BORDER}; margin: 4px 6px; }}")

    def _fill_menu(self, m: QMenu, tray: bool = False) -> None:
        m.clear()
        self._style_menu(m)
        title = self._name.upper() or "SELF"
        a = m.addAction(f"Open {title}")
        a.triggered.connect(lambda *_: self.restore_main())
        a = m.addAction("Scan screen now")
        a.triggered.connect(lambda: self.scan("manual"))
        m.addSeparator()
        for key, label in (("react_to_apps", "Notice when apps open"),
                           ("scan_on_app_open", "Auto-scan when apps open"),
                           ("follow_cursor", "Eyes follow the cursor")):
            a = QAction(label, m)
            a.setCheckable(True)
            a.setChecked(bool(self.s.get(key, True)))
            a.triggered.connect(lambda on, k=key: self._set_opt(k, on))
            m.addAction(a)
        m.addSeparator()
        if self.face_visible():
            a = m.addAction("Hide face  (say “Hey Self” to wake)")
            a.triggered.connect(lambda: self.hide_face(user=True))
        else:
            a = m.addAction("Show face")
            a.triggered.connect(lambda: self.show_face())
        m.addSeparator()
        a = m.addAction(f"Quit {title}")
        a.triggered.connect(lambda *_: self.quit_app())

    def _set_opt(self, key: str, on: bool) -> None:
        self.s[key] = bool(on)
        if key == "follow_cursor" and self.mini:
            self.mini.follow_cursor = bool(on)
        self._save()

    def _show_menu(self, gpos: QPoint) -> None:
        m = QMenu()
        self._fill_menu(m)
        m.exec(gpos)

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(self._tray_icon(), self)
        menu = QMenu()
        menu.aboutToShow.connect(lambda: self._fill_menu(menu, tray=True))
        self._tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray)
        self._update_tray()
        self.tray.show()

    def _on_tray(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore_main()

    def _update_tray(self) -> None:
        if self.tray:
            self.tray.setToolTip(f"{self._name.upper() or 'SELF'} — click to open")

    def _tray_icon(self) -> QIcon:
        pm = QPixmap(64, 64)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        try:
            av = RealisticAvatar(skin=self.s.get("skin", "light"))
            clip = QPainterPath()
            clip.addEllipse(QPointF(32, 32), 30, 30)
            p.setClipPath(clip)
            p.fillPath(clip, QBrush(QColor(4, 20, 28)))
            k, yo = RealisticAvatar.MINI
            av.paint(p, 32, 32 - yo * 30 * k, 30 * k, QColor(self.C.PRI), QColor(self.C.PRI), QColor(self.C.BG))
            p.setClipping(False)
            p.setPen(QPen(QColor(self.C.PRI), 2.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(32, 32), 30, 30)
        finally:
            p.end()
        return QIcon(pm)

    def quit_app(self) -> None:
        self.shutdown()
        QApplication.quit()


# ═════════════════════════════════════════════════════════════════════════════
#  4.  PLUGIN GLUE — attaches everything to the running window
# ═════════════════════════════════════════════════════════════════════════════
PLUGIN = {
    "name": "self_face",
    "description": (
        "Controls SELF's animated face and the small floating face on the desktop. Use when the "
        "user asks to hide or show the face, to go small / minimise into the mini face, to come back "
        "or open the full window, or to scan what is open on the PC (apps and windows). "
        "action: 'hide', 'show', 'minimize', 'open', 'scan' or 'status'. "
        "For describing what is actually on the screen in detail, use the screen tool instead."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "'hide', 'show', 'minimize', 'open', 'scan' or 'status'.",
            }
        },
    },
}


class _FallbackColors:
    BG, PANEL, PANEL2 = "#00060a", "#010d14", "#010f18"
    BORDER, BORDER_B = "#0d3347", "#1a5c7a"
    PRI, PRI_DIM = "#00d4ff", "#007a99"
    ACC, ACC2, GREEN, MUTED_C = "#ff6b00", "#ffcc00", "#00ff88", "#ff3366"
    TEXT, WHITE = "#8ffcff", "#d8f8ff"


@_safe_class
class _WindowWatcher(QObject):
    """Event filter on the main window: minimise / show / close."""

    def __init__(self, comp: Companion, parent=None):
        super().__init__(parent)
        self._comp = comp

    def eventFilter(self, obj, ev):
        try:
            t = ev.type()
            if t == QEvent.Type.WindowStateChange:
                _log(f"event: window state changed (minimised={obj.isMinimized()})")
                if obj.isMinimized():
                    self._comp.on_main_minimized()
                else:
                    self._comp.on_main_shown()
            elif t == QEvent.Type.Show:
                self._comp.on_main_shown()
            elif t == QEvent.Type.Close:
                self._comp.shutdown()
        except Exception:
            pass
        return False


@_safe_class
class _Installer(QObject):
    """Lives in the GUI thread. Finds the window (it may not exist yet when the
    plugin is imported), then wires the companion into it."""

    _go = pyqtSignal()
    _undo = pyqtSignal()

    def __init__(self):
        super().__init__()
        app = QApplication.instance()
        self.moveToThread(app.thread())
        self._go.connect(self._boot, Qt.ConnectionType.QueuedConnection)
        self._undo.connect(self.uninstall, Qt.ConnectionType.QueuedConnection)
        self._tries = 0
        self._retry: QTimer | None = None
        self._wake_t: QTimer | None = None
        self.win = None
        self.comp: Companion | None = None
        self._watcher: _WindowWatcher | None = None
        self._orig_avatar = None
        self._awake_prev = None

    def kick(self) -> None:
        if QThread.currentThread() == QApplication.instance().thread():
            self._boot()
        else:
            self._go.emit()

    def request_uninstall(self) -> None:
        """Any thread: tear down on the Qt thread (it owns widgets)."""
        if QThread.currentThread() == QApplication.instance().thread():
            self.uninstall()
        else:
            self._undo.emit()

    @staticmethod
    def _find_window():
        for w in QApplication.topLevelWidgets():
            if hasattr(w, "hud") and hasattr(w, "_log_sig") and hasattr(w, "_assistant_name"):
                return w
        return None

    def _boot(self) -> None:
        if self.comp is not None:
            return
        win = self._find_window()
        if win is None:
            if self._tries in (0, 20, 60, 119):
                _log(f"waiting for the main window (try {self._tries})")
            self._tries += 1
            if self._tries < 120:                         # keep looking for a minute
                if self._retry is None:
                    self._retry = QTimer(self)
                    self._retry.setSingleShot(True)
                    self._retry.timeout.connect(self._boot)
                self._retry.start(500)
            return
        _log("main window found")
        try:
            self._install(win)
            _log("installed OK")
        except Exception as e:                            # noqa: BLE001 - never take the app down
            _log("INSTALL FAILED:\n" + traceback.format_exc())
            print(f"[SELF Face] could not start: {e}  (details in plugins/self_face.log)")

    def _install(self, win) -> None:
        mod = sys.modules.get(type(win).__module__)
        colors = getattr(mod, "C", None) or _FallbackColors
        cfg_dir = Path(getattr(mod, "CONFIG_DIR", Path("config")))
        hud = win.hud
        name = getattr(win, "_assistant_name", "SELF") or "SELF"

        comp = Companion(win, hud, colors, cfg_dir, name)

        # the realistic face replaces the holographic head on the main HUD
        self._orig_avatar = getattr(hud, "_avatar", None)
        if getattr(hud, "hud_style", "face") == "face" and not isinstance(self._orig_avatar, RealisticAvatar):
            hud._avatar = RealisticAvatar(skin=comp.s.get("skin", "light"))

        comp.start()
        self.win, self.comp = win, comp
        win._self_face = comp                              # handle for the backend: notify_wake(), on_scan = ...

        self._watcher = _WindowWatcher(comp, win)
        win.installEventFilter(self._watcher)
        win._log_sig.connect(self._tap)

        # the wake engine already tracks "awake"; a rising edge is a real wake-up
        self._wake_t = QTimer(self)
        self._wake_t.timeout.connect(self._poll_wake)
        self._wake_t.start(400)
        if self.comp.s.get("minimize_to_face", True) and win.isMinimized():
            comp.on_main_minimized()

    def _tap(self, text: str) -> None:
        """Every log line the window shows; the user's own words feed the voice commands."""
        if self.comp is not None and re.match(r"^\s*(you|user)\s*:", text or "", re.I):
            self.comp.feed_transcript(text)

    def _poll_wake(self) -> None:
        gs = getattr(self.win, "wake_get_state", None)
        if not callable(gs):
            return
        try:
            st = gs() or {}
            awake = bool(st.get("awake")) and bool(st.get("enabled", True))
        except Exception:
            return
        if self._awake_prev is False and awake and self.comp is not None:
            self.comp.notify_wake()
        self._awake_prev = awake

    def uninstall(self) -> None:
        try:
            if self._wake_t:
                self._wake_t.stop()
            if self._retry:
                self._retry.stop()
            if self.win is not None:
                if self._watcher:
                    self.win.removeEventFilter(self._watcher)
                try:
                    self.win._log_sig.disconnect(self._tap)
                except Exception:
                    pass
                if self._orig_avatar is not None:
                    self.win.hud._avatar = self._orig_avatar
                if hasattr(self.win, "_self_face"):
                    del self.win._self_face
            if self.comp is not None:
                self.comp.shutdown()
        except Exception:
            pass
        self.comp = None


_installer: _Installer | None = None


def get_companion() -> Companion | None:
    return _installer.comp if _installer else None


def install() -> None:
    """Idempotent. Safe to call from any thread, before or after the window exists."""
    global _installer
    try:
        from memory.config_manager import get_plugin_enabled
        if not get_plugin_enabled("self_face"):
            _log("switched OFF in the Plugin Manager - not starting")
            return
    except Exception:
        pass                                   # no config manager: assume ON

    def _start():
        global _installer
        app = QApplication.instance()
        prev = getattr(app, "_self_face_installer", None)
        if prev is not None:
            prev.request_uninstall()                       # plugin reloaded: replace, don't stack
        _installer = _Installer()
        app._self_face_installer = _installer
        _installer.kick()

    if QApplication.instance() is not None:
        _start()
        return

    def _wait():
        for _ in range(240):
            if QApplication.instance() is not None:
                _start()
                return
            time.sleep(0.5)

    threading.Thread(target=_wait, name="self-face-wait", daemon=True).start()


def uninstall() -> None:
    global _installer
    if _installer is not None:
        _installer.uninstall()
        _installer = None


def run(parameters: dict, player=None, session_memory=None) -> str:
    """Called by the assistant. Everything is routed through the companion's thread-safe entry points."""
    try:
        comp = get_companion()
        if comp is None or not comp._started:
            return "My face isn't running yet. Give it a few seconds after startup and ask again."
        action = str((parameters or {}).get("action") or "status").strip().lower()
        _log(f"tool call: {action}")
        st = comp.snapshot_state()          # plain values: this runs on a worker thread, never touch widgets here

        if action in ("hide", "go away", "hide_face", "disappear"):
            if not st["face"]:
                return "The small face isn't showing right now."
            comp.feed_transcript("hide yourself")
            return "Okay, hiding. Say Hey Self whenever you want me back."
        if action in ("show", "show_face", "appear", "come back"):
            comp.feed_transcript("show your face")
            return "Here I am."
        if action in ("minimize", "minimise", "shrink", "small"):
            if not st["main"]:
                return "I'm already small."
            comp.feed_transcript("minimize yourself")
            return "Shrinking down to the corner."
        if action in ("open", "maximize", "restore", "expand"):
            comp.feed_transcript("open yourself")
            return "Opening the full window."
        if action in ("scan", "look", "scan_screen"):
            comp.feed_transcript("scan my screen")          # the face shows it is looking
            info = comp.watcher.describe() if comp.watcher else ""
            return ("I'm looking at the PC. " + info) if info else "I'm looking, but I can't list the windows on this system."
        # status
        where = ("the small face is showing" if st["face"]
                 else "the full window is open" if st["main"] else "I'm hidden")
        return f"{where.capitalize()}. Say Hey Self to wake me, or ask me to hide, show, minimize or scan."
    except Exception as e:  # noqa: BLE001
        _log("run() failed:\n" + traceback.format_exc())
        return f"Sorry, the face control failed: {e}"


_log(f"plugin imported (python {sys.version.split()[0]}, {platform.system()})")
try:
    install()
except Exception as _e:                    # noqa: BLE001
    _log("install() raised:\n" + traceback.format_exc())
    print(f"[SELF Face] install failed: {_e}")
