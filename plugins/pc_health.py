"""
plugins/pc_health.py - lets Jarvis diagnose this PC when asked.

Say things like "diagnose my PC", "check my computer", "is my PC healthy",
"run a full scan", "check my drivers".

Needs pc_diagnose.py in the Jarvis project root (next to main.py).
"""
import os
import sys
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

PLUGIN = {
    "name": "pc_health",
    "description": (
        "Diagnose the user's computer: CPU, memory, disk space, battery, faulty devices, "
        "corrupted system files and outdated or faulty drivers. Use when the user asks to "
        "diagnose, check, scan or test their PC or computer, or asks about its drivers. "
        "mode 'quick' answers in about 10 seconds; mode 'full' is a deep scan "
        "(system files, disk health, event log, drivers) that runs in the background."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "mode": {
                "type": "STRING",
                "description": "'quick' (default) or 'full' for the deep scan including drivers.",
            }
        },
    },
}

_full_running = threading.Event()


def _summary(report: str) -> str:
    """Short spoken version of the report."""
    if "Problems found:" not in report:
        return "Your PC looks healthy. I found no problems."
    tail = report.split("Problems found:", 1)[1]
    items = [ln.strip()[1:].strip().rstrip(".") for ln in tail.splitlines() if ln.strip().startswith("-")]
    if not items:
        return "Your PC looks healthy. I found no problems."
    spoken = "; ".join(items[:4])
    more = f" Plus {len(items) - 4} more." if len(items) > 4 else ""
    return f"I found {len(items)} problem{'s' if len(items) != 1 else ''}: {spoken}.{more} The full report is on screen."


def _show(player, title: str, report: str):
    if player is None:
        return
    try:
        player.show_content(title, report)
    except Exception:
        pass
    try:
        player.write_log(f"[PC health] {title} done")
    except Exception:
        pass


def _save(pc_diagnose, report: str):
    try:
        pc_diagnose._save_report(report)
    except Exception:
        pass


def _full_worker(pc_diagnose, player):
    try:
        report = pc_diagnose.diagnose(deep=True, drivers=True)
        _save(pc_diagnose, report)
        _show(player, "Full PC scan", report)
    except Exception as e:  # noqa: BLE001
        _show(player, "Full PC scan", f"The scan failed: {e}")
    finally:
        _full_running.clear()


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        try:
            import pc_diagnose
        except ImportError:
            return ("I can't find pc_diagnose.py. It needs to be in the Jarvis folder next to main.py.")

        mode = str((parameters or {}).get("mode") or "quick").strip().lower()

        if mode in ("full", "deep", "all", "drivers"):
            if _full_running.is_set():
                return "A full scan is already running. I'll show the report on screen when it finishes."
            _full_running.set()
            threading.Thread(target=_full_worker, args=(pc_diagnose, player), daemon=True).start()
            note = ""
            if not pc_diagnose._is_admin():
                note = (" Jarvis isn't running as administrator, so the system file check will be skipped. "
                        "Start Jarvis as administrator for the complete scan.")
            return ("Starting a full scan. It can take several minutes and I'll show the report on screen "
                    "when it's done." + note)

        # quick check: run in a thread so a slow PowerShell call can't freeze Jarvis
        result = {}

        def worker():
            try:
                result["report"] = pc_diagnose.diagnose(deep=False, drivers=False)
            except Exception as e:  # noqa: BLE001
                result["error"] = str(e)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=25)

        if "report" in result:
            _show(player, "PC health check", result["report"])
            return _summary(result["report"])
        if "error" in result:
            return f"The check failed: {result['error']}"
        return "The check is taking longer than usual. Try again in a moment."
    except Exception as e:  # noqa: BLE001
        return f"Sorry, the PC check failed: {e}"
