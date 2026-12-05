"""
wake_launcher_vosk.py - listens (offline, no account needed) for "Hey Self" and
starts Jarvis (main.py) when it hears it.

Run it from the folder that holds main.py:
    python wake_launcher_vosk.py              listen, and start Jarvis on "Hey Self"
    python wake_launcher_vosk.py --test       check the microphone and the phrase (shows what it hears)
    python wake_launcher_vosk.py --devices    list the microphones; the one it will try first is marked
    python wake_launcher_vosk.py --device 3   use microphone number 3 (or part of its name, e.g. "realtek")

Setup:
  python -m pip install vosk sounddevice psutil
  Download vosk-model-small-en-us-0.15 from https://alphacephei.com/vosk/models
  and unzip it so the folder sits next to main.py.

Everything it does is written to wake_launcher.log next to this file, and the
output of the Jarvis it starts goes to jarvis_start.log, so a failure is never silent.
"""
import argparse
import array
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import psutil

# ---------- Settings you can change ----------
WAKE_PHRASE = "hey self"
BARE_NAME = "self"            # a lone "self" also counts (only when the recogniser is sure)
MODEL_FOLDER = "vosk-model-small-en-us-0.15"
INPUT_DEVICE = None           # None = Windows default, or a number / part of a name
COOLDOWN = 3                  # seconds to wait after starting Jarvis
# ---------------------------------------------

PROJECT_DIR = Path(__file__).resolve().parent
MAIN_PY = PROJECT_DIR / "main.py"
MODEL_DIR = PROJECT_DIR / MODEL_FOLDER
LOG_FILE = PROJECT_DIR / "wake_launcher.log"
JARVIS_LOG = PROJECT_DIR / "jarvis_start.log"
SAMPLE_RATE = 16000
BLOCK = 4000                  # 0.25 s of audio per read
SILENT_PEAK = 200             # below this the block counts as silence (int16 scale)


def log(msg: str, echo: bool = True) -> None:
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 300_000:
            LOG_FILE.write_text("", encoding="utf-8")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if echo:
        try:
            print(msg, flush=True)
        except Exception:
            pass


# ----------------------------------------------------------------- is Jarvis up?
def _is_jarvis(info: dict) -> bool:
    """A python process running THIS folder's main.py, however it was started
    (full path, or just 'main.py' from inside the folder)."""
    if "python" not in (info.get("name") or "").lower():
        return False
    cwd = info.get("cwd")
    target = MAIN_PY.resolve()
    for arg in (info.get("cmdline") or [])[1:]:
        if os.path.basename(arg).lower() != "main.py":
            continue
        try:
            p = Path(arg)
            if p.is_absolute():
                return p.resolve() == target
            if cwd and (Path(cwd) / p).resolve() == target:
                return True
        except Exception:
            continue
    return False


def jarvis_running() -> bool:
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "cmdline", "cwd"]):
        try:
            if proc.info["pid"] != me and _is_jarvis(proc.info):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def launch_jarvis() -> subprocess.Popen:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # python.exe, not pythonw.exe, so Jarvis has a valid stdout.
    exe = Path(sys.executable).with_name("python.exe")
    if not exe.exists():
        exe = Path(sys.executable)
    out = open(JARVIS_LOG, "ab")
    out.write(f"\n--- started {datetime.datetime.now():%Y-%m-%d %H:%M:%S} ---\n".encode())
    out.flush()
    return subprocess.Popen([str(exe), str(MAIN_PY)], cwd=str(PROJECT_DIR),
                            stdout=out, stderr=subprocess.STDOUT, creationflags=flags)


# --------------------------------------------------------------------- microphone
def _import(name: str):
    try:
        return __import__(name)
    except Exception as e:                      # noqa: BLE001
        log(f"Cannot load '{name}' ({e}). Fix with:  python -m pip install {name}")
        return None


def input_devices(sd) -> list:
    """[(index, name, host api, is_default)] for every device that can record."""
    try:
        default_in = sd.default.device[0]
    except Exception:
        default_in = None
    apis = sd.query_hostapis()
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d.get("max_input_channels", 0) > 0:
            out.append((i, d["name"], apis[d["hostapi"]]["name"], i == default_in))
    return out


def candidate_devices(sd, wanted) -> list:
    devs = input_devices(sd)
    if wanted is not None:
        w = str(wanted).strip().lower()
        picked = [d for d in devs if w == str(d[0]) or w in d[1].lower()]
        if picked:
            return picked
        log(f"No microphone matches '{wanted}'; trying the others.")
    default = [d for d in devs if d[3]]
    rest = [d for d in devs if not d[3]]
    # MME / WASAPI are the forgiving ones; WDM-KS devices often refuse to open.
    rest.sort(key=lambda d: 0 if ("mme" in d[2].lower() or "wasapi" in d[2].lower()) else 1)
    return default + rest


def open_mic(sd, wanted):
    """First microphone that opens AND delivers audio. A broken driver often
    'opens' fine and then never returns a sample, so a read is part of the check."""
    for idx, name, api, _ in candidate_devices(sd, wanted):
        stream = None
        try:
            stream = sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                       blocksize=BLOCK, device=idx)
            stream.start()
            stream.read(BLOCK)
            log(f"Using microphone {idx}: {name} ({api})")
            return stream
        except Exception as e:                  # noqa: BLE001
            log(f"Microphone {idx} ({name}, {api}) failed: {e}")
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
    return None


def close_mic(stream) -> None:
    try:
        stream.stop()
        stream.close()
    except Exception:
        pass


def peak_of(data: bytes) -> int:
    a = array.array("h")
    a.frombytes(data[: len(data) // 2 * 2])
    return max((abs(x) for x in a), default=0)


# ------------------------------------------------------------------------ the phrase
def heard_wake(text: str, final: bool) -> bool:
    words = " ".join(re.sub(r"[^a-z' ]+", " ", (text or "").lower()).split())
    if re.search(rf"\b{re.escape(WAKE_PHRASE)}\b", words):
        return True
    return final and words == BARE_NAME


def _recogniser(model):
    from vosk import KaldiRecognizer
    # Restricted to the wake words (+ "[unk]" for everything else).
    return KaldiRecognizer(model, SAMPLE_RATE, json.dumps([WAKE_PHRASE, BARE_NAME, "[unk]"]))


def listen_until_wake(model, stream) -> None:
    """Blocks until the wake phrase is heard."""
    rec = _recogniser(model)
    last_sound, warned = time.time(), False
    while True:
        data, _ = stream.read(BLOCK)
        data = bytes(data)
        if peak_of(data) > SILENT_PEAK:
            last_sound, warned = time.time(), False
        elif not warned and time.time() - last_sound > 60:
            warned = True
            log("The microphone has been silent for 60 seconds. If you are talking, it is muted "
                "or the wrong device - run:  python wake_launcher_vosk.py --test")
        final = rec.AcceptWaveform(data)
        text = (json.loads(rec.Result()).get("text", "") if final
                else json.loads(rec.PartialResult()).get("partial", ""))
        if text and heard_wake(text, final):
            return


def run_test(model, stream) -> None:
    print("\nSpeak normally, then say 'Hey Self'. Ctrl+C to stop.\n"
          "  level = how loud the microphone hears you (empty bar = it hears nothing)\n", flush=True)
    rec = _recogniser(model)
    loudest = 0
    try:
        while True:
            data, _ = stream.read(BLOCK)
            data = bytes(data)
            pk = peak_of(data)
            loudest = max(loudest, pk)
            final = rec.AcceptWaveform(data)
            text = (json.loads(rec.Result()).get("text", "") if final
                    else json.loads(rec.PartialResult()).get("partial", ""))
            print(f"\rlevel [{'#' * min(30, pk // 500):<30}]  heard: {text:<28}", end="", flush=True)
            if text and heard_wake(text, final):
                print("\n  >>> WAKE PHRASE HEARD - this microphone and the model work.\n", flush=True)
                rec.Reset()
    except KeyboardInterrupt:
        print()
    if loudest <= SILENT_PEAK:
        print("The microphone delivered only silence. It is muted, the wrong device, or its driver "
              "is broken (Device Manager). Try:  python wake_launcher_vosk.py --devices")


# ------------------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser(description="Start Jarvis when you say 'Hey Self'.")
    ap.add_argument("--test", action="store_true", help="check the microphone and the phrase")
    ap.add_argument("--devices", action="store_true", help="list microphones")
    ap.add_argument("--device", default=INPUT_DEVICE, help="microphone number or part of its name")
    args = ap.parse_args()

    sd = _import("sounddevice")
    if sd is None:
        return
    if args.devices:
        for i, name, api, is_def in input_devices(sd):
            print(f"{i:>3}  {name}  [{api}]{'   <- Windows default' if is_def else ''}")
        return

    if not MAIN_PY.exists():
        log(f"Could not find {MAIN_PY}. Put this file next to main.py.")
        return
    if not MODEL_DIR.exists():
        log(f"Could not find the Vosk model folder: {MODEL_DIR}\n"
            "Download and unzip it next to main.py (see the top of this file).")
        return
    if _import("vosk") is None:
        return
    from vosk import Model, SetLogLevel

    SetLogLevel(-1)
    model = Model(str(MODEL_DIR))

    if args.test:
        stream = open_mic(sd, args.device)
        if stream is None:
            log("No microphone could be opened. Fix the microphone driver in Device Manager, "
                "or pick one with --devices / --device.")
            return
        try:
            run_test(model, stream)
        finally:
            close_mic(stream)
        return

    log(f"Listening for '{WAKE_PHRASE}'... (Ctrl+C to quit)")
    while True:
        if jarvis_running():
            time.sleep(2)
            continue
        stream = open_mic(sd, args.device)
        if stream is None:
            log("No working microphone found. Fix the microphone driver (Device Manager), or run "
                "--devices and choose one with --device. Retrying in 15 seconds.")
            time.sleep(15)
            continue
        try:
            listen_until_wake(model, stream)
        except Exception as e:                  # noqa: BLE001
            log(f"Listening error: {e}")
            close_mic(stream)
            time.sleep(5)
            continue
        close_mic(stream)                       # release the mic so Jarvis can use it
        log("Heard the wake phrase - starting Jarvis")
        child = launch_jarvis()
        time.sleep(COOLDOWN)
        if child.poll() is not None:
            log(f"Jarvis exited straight away (code {child.returncode}). The reason is in {JARVIS_LOG.name}.")
            time.sleep(5)
            continue
        while child.poll() is None or jarvis_running():
            time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
