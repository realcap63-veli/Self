"""Official Suno MCP client used by the Music Studio's optional AI beat action.

Authentication uses Suno's supported OAuth flow and the OS credential store;
no Suno password or API key is collected by JARVIS.
"""
from __future__ import annotations

import asyncio
import json
import webbrowser
from urllib.parse import parse_qs, urlparse

SERVER_URL = "https://api.suno.com/mcp"
SERVICE_NAME = "JARVIS Music Studio - Suno MCP"
ACCOUNT_NAME = "oauth"
CALLBACK_HOST = "localhost"
CALLBACK_PORT = 8765


class _CredentialStorage:
    """Persist the OAuth client record and tokens in the OS credential store."""

    def __init__(self):
        try:
            import keyring
            from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
        except ImportError as exc:
            raise RuntimeError(
                "Suno support needs the MCP and keyring packages. Install the "
                "Music Studio dependencies from requirements.txt, then restart JARVIS."
            ) from exc
        self.keyring = keyring
        self.OAuthClientInformationFull = OAuthClientInformationFull
        self.OAuthToken = OAuthToken

    def _get(self, suffix, model):
        value = self.keyring.get_password(SERVICE_NAME, ACCOUNT_NAME + ":" + suffix)
        if not value:
            return None
        try:
            return model.model_validate_json(value)
        except Exception:
            return None

    def _set(self, suffix, value):
        self.keyring.set_password(
            SERVICE_NAME, ACCOUNT_NAME + ":" + suffix, value.model_dump_json()
        )

    async def get_tokens(self):
        return self._get("tokens", self.OAuthToken)

    async def set_tokens(self, tokens):
        self._set("tokens", tokens)

    async def get_client_info(self):
        return self._get("client", self.OAuthClientInformationFull)

    async def set_client_info(self, client_info):
        self._set("client", client_info)

    def reset_if_redirect_changed(self, redirect_uri):
        """Forget a stored OAuth registration tied to an older callback URI."""
        client = self._get("client", self.OAuthClientInformationFull)
        registered = [str(uri) for uri in (getattr(client, "redirect_uris", None) or [])]
        if redirect_uri in registered:
            return
        for suffix in ("tokens", "client"):
            try:
                self.keyring.delete_password(
                    SERVICE_NAME, ACCOUNT_NAME + ":" + suffix
                )
            except Exception:
                pass


async def _connect_and_generate(spec: dict) -> str:
    try:
        import httpx
        from pydantic import AnyUrl
        from mcp import ClientSession
        from mcp.client.auth import OAuthClientProvider
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared.auth import OAuthClientMetadata
    except ImportError as exc:
        raise RuntimeError(
            "Suno support needs the MCP and keyring packages. Install the "
            "Music Studio dependencies from requirements.txt, then restart JARVIS."
        ) from exc

    storage = _CredentialStorage()
    loop = asyncio.get_running_loop()
    callback_future = loop.create_future()
    # The registered redirect must stay identical between runs because the
    # OAuth client record and refresh token are persisted in the OS keyring.
    redirect_uri = f"http://{CALLBACK_HOST}:{CALLBACK_PORT}/callback"

    async def handle_callback_request(reader, writer):
        try:
            request_line = (await asyncio.wait_for(reader.readline(), 20)).decode(
                "ascii", errors="replace"
            )
            target = request_line.split(" ")[1] if len(request_line.split(" ")) > 1 else "/"
            params = parse_qs(urlparse(target).query)
            code = params.get("code", [None])[0]
            state = params.get("state", [None])[0]
            error = params.get("error", [None])[0]
            if error:
                raise RuntimeError("Suno authorization was declined or failed.")
            if not code:
                raise RuntimeError("Suno did not return an authorization code.")
            if not callback_future.done():
                callback_future.set_result((code, state))
            body = b"Suno is connected to JARVIS. You can close this browser tab."
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except Exception as exc:
            if not callback_future.done():
                callback_future.set_exception(exc)
            body = b"Suno authorization did not complete. Return to JARVIS."
            try:
                writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n" + body)
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    try:
        server = await asyncio.start_server(
            handle_callback_request, host=CALLBACK_HOST, port=CALLBACK_PORT
        )
    except OSError as exc:
        raise RuntimeError(
            f"Suno sign-in needs localhost port {CALLBACK_PORT}. Close the app "
            "currently using that port, then try again."
        ) from exc
    storage.reset_if_redirect_changed(redirect_uri)

    async def redirect_handler(auth_url: str):
        if not webbrowser.open(auth_url):
            raise RuntimeError("Could not open the Suno sign-in page in your browser.")

    async def callback_handler():
        return await asyncio.wait_for(callback_future, timeout=300)

    oauth = OAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=OAuthClientMetadata(
            client_name="JARVIS Music Studio",
            redirect_uris=[AnyUrl(redirect_uri)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        ),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )

    prompt = _beatbox_prompt(spec)
    try:
        async with server:
            async with httpx.AsyncClient(auth=oauth, timeout=90) as http_client:
                async with streamable_http_client(SERVER_URL, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        available = await session.list_tools()
                        tool = _find_create_tool(available.tools)
                        if tool is None:
                            names = ", ".join(item.name for item in available.tools[:20])
                            raise RuntimeError(
                                "Suno connected, but I could not identify its music creation "
                                f"tool. Available tools: {names or 'none'}"
                            )
                        arguments = _make_arguments(tool, prompt, spec)
                        result = await session.call_tool(tool.name, arguments)
                        summary = _result_text(result)
                        if getattr(result, "isError", False):
                            raise RuntimeError("Suno rejected the generation request: " + summary)

                        # Creation is asynchronous. When Suno returns clip IDs,
                        # use its own wait tool so the user gets a playable result
                        # or status in the studio instead of only a queued response.
                        clip_ids = _extract_clip_ids(result)
                        wait_tool = next((item for item in available.tools
                                          if str(getattr(item, "name", "")).lower().replace("_", "-")
                                          in {"audio-wait", "mcp__suno__audio-wait"}), None)
                        if clip_ids and wait_tool:
                            wait_args = _make_wait_arguments(wait_tool, clip_ids)
                            ready = await session.call_tool(wait_tool.name, wait_args)
                            ready_text = _result_text(ready)
                            if getattr(ready, "isError", False):
                                raise RuntimeError("Suno created the beat but could not check its status: " + ready_text)
                            summary = "\n\n".join(value for value in (summary, ready_text) if value)
                        return summary or "Suno accepted the beat idea. Check your Suno Library for the result."
    finally:
        server.close()
        await server.wait_closed()


def _beatbox_prompt(spec: dict) -> str:
    drums = spec.get("drums") or {}
    rhythm = "; ".join(
        f"{name}: 16th-note steps {', '.join(map(str, positions)) or 'none'}"
        for name, positions in drums.items()
    )
    chords = ", ".join(spec.get("chords") or [])
    direction = str(spec.get("suno_direction") or "").strip()
    prompt = (
        f"Create a full, polished instrumental beat from this original beatbox idea. "
        f"Target {int(spec.get('bpm', 100))} BPM in 4/4, in the style of "
        f"{spec.get('genre', 'hip-hop')}. Preserve the groove of this detected 16-step "
        f"drum pattern: {rhythm}. Use a {spec.get('mode', 'minor')} feel in "
        f"{spec.get('key', 'C')} with these chord ideas: {chords}. Build a strong "
        f"kick and bass foundation, crisp snare, musical percussion, layered harmony, "
        f"ear-catching instrumental hook, tasteful transitions and a clean ending. "
        f"No lead vocals or lyrics. Make it sound cohesive and professionally mixed, "
        f"while keeping the user's rhythm recognizable. Do not imitate an existing song."
    )
    if direction:
        prompt += " Additional direction from the user: " + direction[:500]
    return prompt


def _result_text(result) -> str:
    messages = [
        str(item.text) for item in (getattr(result, "content", []) or [])
        if getattr(item, "text", None)
    ]
    summary = "\n".join(messages).strip()
    if summary:
        return summary
    structured = getattr(result, "structuredContent", None)
    return json.dumps(structured, ensure_ascii=False) if structured else ""


def _extract_clip_ids(result) -> list[str]:
    candidates = [getattr(result, "structuredContent", None)]
    for item in (getattr(result, "content", []) or []):
        text_value = getattr(item, "text", None)
        if text_value:
            try:
                candidates.append(json.loads(text_value))
            except (TypeError, ValueError):
                pass
    for payload in candidates:
        if not isinstance(payload, dict):
            continue
        for key in ("clip_ids", "ids"):
            values = payload.get(key)
            if isinstance(values, list):
                ids = [str(value) for value in values if value]
                if ids:
                    return ids[:4]
        value = payload.get("id")
        if value:
            return [str(value)]
    return []


def _make_wait_arguments(tool, clip_ids: list[str]) -> dict:
    schema = getattr(tool, "inputSchema", None) or {}
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    if "ids" in properties:
        args = {"ids": clip_ids[:4]}
    elif "id" in properties:
        args = {"id": clip_ids[0]}
    else:
        return {}
    until = properties.get("until", {}) if isinstance(properties, dict) else {}
    options = until.get("enum", []) if isinstance(until, dict) else []
    if "playable" in options:
        args["until"] = "playable"
    elif "complete" in options:
        args["until"] = "complete"
    elif isinstance(until, dict) and "default" in until:
        args["until"] = until["default"]
    return args


def _find_create_tool(tools):
    ranked = []
    for tool in tools:
        name = str(getattr(tool, "name", "")).lower().replace("_", "-")
        desc = str(getattr(tool, "description", "")).lower()
        if name in {"audio-create", "create-audio", "music-create", "create-music"}:
            return tool
        if ("create" in name or "generate" in name) and ("audio" in name or "music" in name or "song" in name):
            ranked.append((3, tool))
        elif ("create" in desc or "generate" in desc) and ("music" in desc or "song" in desc):
            ranked.append((2, tool))
    return max(ranked, key=lambda entry: entry[0])[1] if ranked else None


def _make_arguments(tool, prompt: str, spec: dict) -> dict:
    schema = getattr(tool, "inputSchema", None) or {}
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = schema.get("required", []) if isinstance(schema, dict) else []
    name = str(getattr(tool, "name", "")).lower().replace("_", "-")
    # Suno's documented audio-create simple mode accepts `description` by itself.
    # Keep it in that mode so its schema does not reject mixed style/lyrics fields.
    if name == "audio-create" and "description" in properties:
        args = {"description": prompt}
        if "instrumental" in properties:
            args["instrumental"] = True
        return args
    args = {}
    aliases = {
        "prompt": prompt, "description": prompt, "idea": prompt,
        "style": f"{spec.get('genre', 'hip-hop')}, instrumental beat, {spec.get('bpm', 100)} BPM",
        "styles": f"{spec.get('genre', 'hip-hop')}, instrumental beat, {spec.get('bpm', 100)} BPM",
        "title": str(spec.get("title") or "Beatbox Beat"),
        "lyrics": "", "instrumental": True, "is_instrumental": True,
        "bpm": int(spec.get("bpm", 100)), "tempo": int(spec.get("bpm", 100)),
        "audio": None, "audio_url": None, "audio_path": None,
    }
    for key in properties:
        normalized = key.lower()
        if normalized in aliases and aliases[normalized] is not None:
            args[key] = aliases[normalized]
    missing = []
    for key in required:
        if key in args:
            continue
        definition = properties.get(key, {}) if isinstance(properties, dict) else {}
        if not isinstance(definition, dict):
            missing.append(key)
            continue
        if "default" in definition:
            args[key] = definition["default"]
        elif definition.get("enum"):
            args[key] = definition["enum"][0]
        elif definition.get("type") == "boolean":
            args[key] = False
        elif definition.get("type") == "array":
            args[key] = []
        elif definition.get("type") == "object":
            args[key] = {}
        elif definition.get("type") == "number" or definition.get("type") == "integer":
            args[key] = definition.get("minimum", 0)
        elif definition.get("type") == "string":
            # A required field such as "mode" often constrains the creation
            # request; use a schema-advertised enum above, else a neutral value.
            args[key] = ""
        else:
            missing.append(key)
    if missing:
        raise RuntimeError(
            "Suno's current creation tool requires unsupported input fields: "
            + ", ".join(map(str, missing))
        )
    return args


def generate_from_beatbox(spec: dict) -> str:
    """Connect to Suno via official MCP, then create a song from detected beatbox details."""
    try:
        return asyncio.run(_connect_and_generate(spec))
    except Exception as exc:
        return f"Suno generation failed: {exc}"
