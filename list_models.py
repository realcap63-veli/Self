"""
list_models.py - shows which models your Groq / OpenRouter key can really use today,
so you can copy a working name into Jarvis's settings.

    python list_models.py

It asks for the key (typing is hidden) and does not save it anywhere.
Press Enter to skip a provider.
"""
import getpass
import json
import re
import sys
import urllib.error
from pathlib import Path
import urllib.request


def saved_key(word: str) -> str:
    """Looks in Jarvis's config/api_keys.json (read only) for a key whose name contains `word`."""
    try:
        data = json.loads((Path(__file__).resolve().parent / "config" / "api_keys.json")
                          .read_text(encoding="utf-8"))
    except Exception:
        return ""

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                p = f"{path}.{k}".lower()
                if isinstance(v, str):
                    if word in p and ("key" in p or "token" in p) and len(v.strip()) >= 15:
                        return v.strip()
                else:
                    r = walk(v, p)
                    if r:
                        return r
        return ""

    return walk(data, "")


def ask_key(name: str, word: str) -> str:
    key = saved_key(word)
    if key:
        print(f"{name}: using the key already saved in Jarvis ({len(key)} characters, starts '{key[:4]}').")
        return key
    key = getpass.getpass(f"{name} key (Enter to skip): ")
    key = "".join(key.split()).strip("\"'")
    if key:
        print(f"  got {len(key)} characters, starts '{key[:4]}'")
    return key


def get(url: str, key: str):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key,
                                               "User-Agent": "Mozilla/5.0 (list_models)"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")[:300]
            return e.code, {"error": body}
        except Exception:
            return e.code, {}
    except Exception as e:                                   # noqa: BLE001
        return 0, {"error": f"{type(e).__name__}: {e}"}


def groq() -> None:
    key = ask_key("Groq", "groq")
    if not key:
        return
    status, data = get("https://api.groq.com/openai/v1/models", key)
    if status == 401:
        print("  Groq rejected the key (401) - make a new one at console.groq.com.\n")
        return
    if status != 200:
        print(f"  Groq did not answer properly ({status}) {data.get('error', '')}\n")
        return
    ids = sorted(m["id"] for m in data.get("data", [])
                 if not re.search(r"whisper|tts|guard|embed|playai|orpheus", m["id"], re.I))
    print("  Groq key works. Chat models you can use:")
    for i in ids:
        tag = "   <- can read images (needed for Auto chat)" if re.search(r"llama-4|vision|scout|maverick", i) else ""
        print(f"    {i}{tag}")
    print()


def openrouter() -> None:
    key = ask_key("OpenRouter", "openrouter")
    if not key:
        return
    status, data = get("https://openrouter.ai/api/v1/auth/key", key)
    if status == 401:
        print("  OpenRouter rejected the key (401) - make a new one at openrouter.ai/keys.\n")
        return
    status, data = get("https://openrouter.ai/api/v1/models", key)
    if status != 200:
        print(f"  OpenRouter did not answer properly ({status}) {data.get('error', '')}\n")
        return
    free, vision = [], []
    for m in data.get("data", []):
        mid = m.get("id", "")
        if not mid.endswith(":free"):
            continue
        free.append(mid)
        if "image" in (m.get("architecture") or {}).get("input_modalities", []):
            vision.append(mid)
    print("  OpenRouter key works.")
    print("  Free models that can read images (use one of these for Auto chat):")
    for i in sorted(vision) or ["(none right now)"]:
        print(f"    {i}")
    print("  Other free models (fine for normal Jarvis chat):")
    for i in sorted(set(free) - set(vision))[:25]:
        print(f"    {i}")
    print()


if __name__ == "__main__":
    groq()
    openrouter()
    input("Done. Press Enter to close.")
