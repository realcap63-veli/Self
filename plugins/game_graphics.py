"""Practical graphics recommendations for games on integrated GPUs.

This plugin reports settings to try; it does not alter game files or inject an
overlay. Game options differ, so the profile stays conservative and reversible.
"""

import json
import os
import platform
import subprocess
from pathlib import Path


PLUGIN = {
    "name": "game_graphics",
    "description": (
        "Help make PC games run more smoothly and look clearer on integrated "
        "graphics, especially Intel Iris Xe. Use when asked to optimize game "
        "graphics, improve FPS, reduce graphics load, or improve in-game "
        "contrast. This tool detects the graphics adapter and displays a "
        "reversible settings guide; it can also list games found in common "
        "libraries. It does not change game files or use an overlay."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "'recommend' for graphics advice or 'list_games' to scan common PC game libraries.",
            },
            "game": {
                "type": "STRING",
                "description": "Optional game title, used to label the profile.",
            },
            "priority": {
                "type": "STRING",
                "description": "Optional preference: performance, balanced, or quality. Defaults to balanced.",
            },
        },
        "required": [],
    },
}


def _installed_games() -> list[tuple[str, str]]:
    """Best-effort fresh scan of common Windows PC game library locations."""
    if platform.system() != "Windows":
        return []

    found: dict[str, tuple[str, str]] = {}

    def add(name: str, source: str):
        clean = str(name or "").strip()
        key = clean.casefold()
        if clean and key not in found:
            found[key] = (clean, source)

    # Steam manifests include every library configured in Steam.
    try:
        from actions.game_updater import _find_steam_path, _get_steam_games
        steam = _find_steam_path()
        if steam:
            for item in _get_steam_games(steam):
                if int(item.get("state") or 0) & 4:
                    add(item.get("name", ""), "Steam")
    except Exception:
        pass

    # Epic's local manifests include the game name and install location.
    program_data = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
    epic_manifests = program_data / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    try:
        for manifest in epic_manifests.glob("*.item"):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
                location = Path(str(data.get("InstallLocation") or ""))
                name = str(data.get("DisplayName") or "").strip()
                if name and location.is_dir():
                    add(name, "Epic Games")
            except Exception:
                continue
    except OSError:
        pass

    # Some launchers and Xbox installations do not expose a common manifest.
    # Inspect only known game-library roots, not whole disks or WindowsApps.
    drive_roots = [Path("C:/")]
    if os.name == "nt":
        try:
            import ctypes
            mask = int(ctypes.windll.kernel32.GetLogicalDrives())
            drive_roots = [Path(f"{chr(65 + i)}:/") for i in range(26) if mask & (1 << i)]
        except Exception:
            pass
    roots = []
    for drive in drive_roots:
        roots.extend([
            drive / "XboxGames",
            drive / "Program Files" / "EA Games",
            drive / "Program Files (x86)" / "EA Games",
            drive / "Program Files" / "Ubisoft" / "Ubisoft Game Launcher" / "games",
            drive / "Program Files (x86)" / "Ubisoft" / "Ubisoft Game Launcher" / "games",
            drive / "GOG Games",
            drive / "Program Files (x86)" / "GOG Galaxy" / "Games",
        ])
    for root in roots:
        try:
            for child in root.iterdir():
                if child.is_dir():
                    add(child.name, root.name or str(root))
        except OSError:
            continue

    return sorted(found.values(), key=lambda item: item[0].casefold())


def _detect_adapters() -> list[str]:
    """Read installed Windows display adapter names without changing settings."""
    if platform.system() != "Windows":
        return []

    command = [
        "powershell",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "$ErrorActionPreference='Stop'; Get-CimInstance Win32_VideoController "
        "| Select-Object -ExpandProperty Name | ConvertTo-Json -Compress",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
            creationflags=flags,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return []
        values = json.loads(result.stdout)
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            return []
        return [str(value).strip() for value in values if str(value).strip()]
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []


def _profile(priority: str, intel_iris: bool) -> str:
    if priority == "performance":
        resolution = "Try 1280×720 first; move up to 1600×900 if frame rate stays stable."
        upscaler = "Use XeSS or FSR in Balanced mode, then Performance only if needed."
        frame_rate = "Cap at 30 or 45 FPS for demanding games; try 60 FPS in lighter games."
    elif priority == "quality":
        resolution = "Keep the display's native resolution if performance is smooth; otherwise try 1600×900."
        upscaler = "Use XeSS or FSR in Quality mode if the game offers it."
        frame_rate = "A steady 30 or 45 FPS can look better than an unstable higher rate."
    else:
        resolution = "Start at 1600×900; use 1280×720 for demanding games or if frame rate drops."
        upscaler = "Use XeSS or FSR in Quality mode; switch to Balanced if you need more FPS."
        frame_rate = "Try a 45 or 60 FPS cap, choosing the highest rate the game can hold steadily."

    if intel_iris:
        texture = "Keep textures at Medium to start; integrated graphics shares system memory."
    else:
        texture = "Start textures at Low or Medium, then raise them if the game remains smooth."

    return (
        f"- Resolution: {resolution}\n"
        f"- Upscaling: {upscaler}\n"
        "- Lower-cost settings: put shadows, ambient occlusion, reflections, and volumetric effects on Low or Off.\n"
        f"- Textures: {texture}\n"
        "- Anti-aliasing: use the game's Low setting; avoid high MSAA on integrated graphics.\n"
        f"- Frame rate: {frame_rate}"
    )


def _is_fc26(game: str) -> bool:
    normalized = "".join(char for char in game.lower() if char.isalnum())
    return normalized in {"fifa26", "easportsfc26", "fc26"}


def _fc26_profile(priority: str) -> str:
    """FC 26 has its own render scale and dynamic resolution controls."""
    if priority == "performance":
        scale = "Keep Render Scale at 100% first; if FPS drops, lower it in steps to 90%, then 80%."
        dynamic = "Turn on Dynamic Resolution Scaling and set the target to 60 FPS; if it still cannot hold, cap at 30 FPS."
    elif priority == "quality":
        scale = "Keep Render Scale at 100% at 1280×720. Only try 1600×900 if play stays smooth."
        dynamic = "Leave Dynamic Resolution Scaling off initially so image sharpness stays consistent; enable it at a 60 FPS target if needed."
    else:
        scale = "Start at 100% Render Scale; if the match stutters, lower it to 90%, then 80%."
        dynamic = "Try Dynamic Resolution Scaling with a 60 FPS target; lower the target or cap to 30 FPS if the game cannot hold it."

    return (
        "- Graphics Preset: Low.\n"
        "- Display: Fullscreen at 1280×720 to start.\n"
        f"- Render Scale: {scale}\n"
        f"- Dynamic resolution: {dynamic}\n"
        "- Rendering Quality: Low; Strand Based Hair: Off; Ambient Occlusion: Low or Off.\n"
        "- Grass, Crowd, and Cloth Quality: Low. Motion Blur: Off for a clearer view of players and the ball.\n"
        "- Frame Rate Limit: Try 60 FPS first; use 30 FPS if it is unstable.\n"
        "- After changing graphics quality, restart the game if it asks for it."
    )


def _make_report(game: str, priority: str) -> tuple[str, str, str]:
    adapters = _detect_adapters()
    adapter_line = "Graphics adapter could not be read automatically."
    intel_iris = False
    if adapters:
        adapter_line = "Detected graphics: " + ", ".join(adapters)
        intel_iris = any("intel" in name.lower() and ("iris" in name.lower() or "uhd" in name.lower())
                         for name in adapters)

    normalized_priority = priority.strip().lower()
    if normalized_priority not in {"performance", "balanced", "quality"}:
        normalized_priority = "balanced"

    is_fc26 = _is_fc26(game)
    title = "EA SPORTS FC 26 graphics profile" if is_fc26 else (
        f"Game graphics profile: {game}" if game else "Game graphics profile"
    )
    profile = _fc26_profile(normalized_priority) if is_fc26 else _profile(normalized_priority, intel_iris)
    gpu_caveat = (
        "\nCompatibility note: EA lists a GTX 1050 Ti or Radeon RX 570 as the minimum graphics card. "
        "Intel Iris Xe is integrated graphics and is not listed as meeting that minimum, so stable performance or compatibility is not guaranteed.\n"
        if is_fc26 and intel_iris else "\n"
    )
    report = (
        f"{adapter_line}\n"
        f"Preference: {normalized_priority.title()}\n\n"
        f"Try these in {'EA SPORTS FC 26' if is_fc26 else 'the game'}'s graphics menu:\n"
        f"{profile}\n"
        f"{gpu_caveat}"
        "Contrast and visibility:\n"
        "1. Use the game's brightness or gamma calibration screen first. Raise it only until dark details are visible; stop before black areas turn grey.\n"
        "2. If the image still looks flat, open Intel Graphics Software or Intel Graphics Command Center and look under Display > Color. Make one small contrast change at a time, then check both dark and bright details. Menu names vary by driver version.\n"
        "3. Revert the change if bright areas lose detail or colors look harsh.\n\n"
        "This profile only gives recommendations. It does not edit game files or add GPU load, and the settings can be changed back in the game's menu."
    )
    spoken_game = "EA SPORTS FC 26" if is_fc26 else "game"
    spoken = (
        f"I found {adapters[0]} and prepared {spoken_game} settings for {normalized_priority} visuals. "
        "The settings guide, including a careful contrast adjustment, is on screen."
        if adapters else
        f"I prepared {spoken_game} settings for {normalized_priority} visuals. "
        "The settings and contrast guide is on screen."
    )
    return title, report, spoken


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        parameters = parameters if isinstance(parameters, dict) else {}
        action = str(parameters.get("action") or "recommend").strip().lower()
        if action == "list_games":
            games = _installed_games()
            if games:
                rows = [f"- {name} ({source})" for name, source in games]
                report = (
                    f"Found {len(games)} installed games in common libraries.\n\n"
                    + "\n".join(rows)
                    + "\n\nThe scan checks Steam, Epic, XboxGames, EA Games, Ubisoft, and GOG locations. "
                    "For any title not listed, ask for its name and I can still prepare a general profile."
                )
            else:
                report = (
                    "I did not find games in the common libraries on this PC.\n\n"
                    "The scan checks Steam, Epic, XboxGames, EA Games, Ubisoft, and GOG locations. "
                    "Tell me a game's name for a general profile."
                )
            if player is not None:
                try:
                    player.show_content("Installed games", report)
                except Exception:
                    pass
            return f"I found {len(games)} games in common libraries. The list is on screen." if games else "I couldn't find games in the common libraries; the scan details are on screen."

        if action != "recommend":
            return "Choose recommend for a graphics profile or list_games to scan common libraries."
        game = str(parameters.get("game") or "").strip()[:100]
        priority = str(parameters.get("priority") or "balanced")
        title, report, spoken = _make_report(game, priority)
        if player is not None:
            try:
                player.show_content(title, report)
            except Exception:
                pass
            try:
                player.write_log("[Game graphics] Profile displayed")
            except Exception:
                pass
        return spoken
    except Exception as exc:  # Plugins must never raise into the assistant loop.
        return f"I couldn't prepare the game graphics guide: {exc}"
