"""JARVIS controls for OBS Studio recording and streaming.

OBS remains responsible for capture, encoding, account sign-in, and destination
configuration. This plugin talks to the OBS WebSocket on localhost only, so the
OBS password is never sent over the LAN or to a language model.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import uuid


_NAMESPACE = "game_studio"
_MAX_FRAME = 1_000_000
_STREAM_SCENE = "JARVIS Game Stream"
_GAME_SOURCE = "JARVIS Game Capture"
_FACE_SOURCE = "JARVIS DroidCam Facecam"
_LEGACY_FACE_SOURCE = "JARVIS Phone Facecam"
_DROIDCAM_KIND = "droidcam_obs"
_DROIDCAM_WIFI_ID = "dev_id_wifi"


def _config() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        value = get_plugin_config(_NAMESPACE)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _loopback(host: str) -> bool:
    return host.strip().lower() in {"localhost", "127.0.0.1", "::1"}


class _ObsSocket:
    """Small OBS WebSocket v5 client using only the Python standard library."""

    def __init__(self, host: str, port: int, password: str):
        host = str(host or "127.0.0.1").strip()
        if not _loopback(host):
            raise ValueError("For safety, JARVIS connects to OBS on this PC only (localhost).")
        if not 1 <= int(port) <= 65535:
            raise ValueError("OBS WebSocket port must be between 1 and 65535.")

        self.host = host
        self.port = int(port)
        self.password = str(password or "")
        self.sock: socket.socket | None = None
        self._buffer = bytearray()

    def __enter__(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=1.5)
        self.sock.settimeout(1.5)
        self._upgrade()
        self._identify()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _recv_exact(self, count: int) -> bytes:
        if self.sock is None:
            raise ConnectionError("OBS connection is closed.")
        while len(self._buffer) < count:
            chunk = self.sock.recv(max(4096, count - len(self._buffer)))
            if not chunk:
                raise ConnectionError("OBS closed its WebSocket connection.")
            self._buffer.extend(chunk)
            if len(self._buffer) > _MAX_FRAME + 65536:
                raise ConnectionError("OBS sent an unexpectedly large WebSocket message.")
        value = bytes(self._buffer[:count])
        del self._buffer[:count]
        return value

    def _upgrade(self):
        if self.sock is None:
            raise ConnectionError("OBS connection is closed.")
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        header_host = f"[{self.host}]" if ":" in self.host else self.host
        request = (
            f"GET / HTTP/1.1\r\nHost: {header_host}:{self.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        header = bytearray()
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("OBS closed the connection before WebSocket setup.")
            header.extend(chunk)
            if len(header) > 65536:
                raise ConnectionError("OBS returned oversized WebSocket headers.")

        split = header.index(b"\r\n\r\n") + 4
        raw_headers = bytes(header[:split]).decode("latin-1", errors="replace")
        self._buffer.extend(header[split:])
        lines = raw_headers.split("\r\n")
        if not lines or " 101 " not in f" {lines[0]} ":
            raise ConnectionError("OBS WebSocket is not enabled. Enable it in OBS > Tools > WebSocket Server Settings.")

        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("OBS returned an invalid WebSocket handshake.")

    def _send_frame(self, opcode: int, payload: bytes):
        if self.sock is None:
            raise ConnectionError("OBS connection is closed.")
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            header = bytes((0x80 | opcode, 0x80 | size))
        elif size <= 0xFFFF:
            header = bytes((0x80 | opcode, 0x80 | 126)) + struct.pack("!H", size)
        else:
            header = bytes((0x80 | opcode, 0x80 | 127)) + struct.pack("!Q", size)
        masked = bytes(byte ^ mask[index & 3] for index, byte in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def _send_json(self, value: dict):
        self._send_frame(1, json.dumps(value, separators=(",", ":")).encode("utf-8"))

    def _recv_message(self) -> tuple[int, bytes]:
        fragments = bytearray()
        message_opcode = None
        while True:
            first, second = self._recv_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._recv_exact(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._recv_exact(8))[0]
            if size > _MAX_FRAME:
                raise ConnectionError("OBS WebSocket frame exceeded the safety limit.")
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(size)
            if masked:
                payload = bytes(byte ^ mask[index & 3] for index, byte in enumerate(payload))

            if opcode == 8:
                raise ConnectionError("OBS closed its WebSocket connection.")
            if opcode == 9:
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode in (1, 2):
                message_opcode = opcode
                fragments.extend(payload)
            elif opcode == 0:
                fragments.extend(payload)
            else:
                continue
            if len(fragments) > _MAX_FRAME:
                raise ConnectionError("OBS WebSocket message exceeded the safety limit.")
            if fin and message_opcode is not None:
                return message_opcode, bytes(fragments)

    def _recv_json(self) -> dict:
        opcode, payload = self._recv_message()
        if opcode != 1:
            raise ConnectionError("OBS sent a non-text WebSocket message.")
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConnectionError("OBS sent invalid JSON over WebSocket.") from exc
        if not isinstance(value, dict):
            raise ConnectionError("OBS sent an invalid protocol message.")
        return value

    def _identify(self):
        hello = self._recv_json()
        if hello.get("op") != 0:
            raise ConnectionError("OBS did not send the expected WebSocket greeting.")
        details = hello.get("d") or {}
        auth_info = details.get("authentication")
        authentication = None
        if auth_info:
            if not self.password:
                raise ConnectionError("OBS requires a WebSocket password. Add it in JARVIS plugin settings.")
            secret = base64.b64encode(
                hashlib.sha256((self.password + str(auth_info.get("salt", ""))).encode("utf-8")).digest()
            ).decode("ascii")
            authentication = base64.b64encode(
                hashlib.sha256((secret + str(auth_info.get("challenge", ""))).encode("utf-8")).digest()
            ).decode("ascii")

        identify_data = {"rpcVersion": min(1, int(details.get("rpcVersion", 1)))}
        if authentication:
            identify_data["authentication"] = authentication
        self._send_json({"op": 1, "d": identify_data})

        while True:
            msg = self._recv_json()
            if msg.get("op") == 2:
                return

    def call(self, request_type: str, request_data: dict | None = None) -> dict:
        request_id = str(uuid.uuid4())
        data = {"requestType": request_type, "requestId": request_id}
        if request_data:
            data["requestData"] = request_data
        self._send_json({"op": 6, "d": data})
        while True:
            msg = self._recv_json()
            if msg.get("op") != 7:
                continue
            result = msg.get("d") or {}
            if result.get("requestId") != request_id:
                continue
            status = result.get("requestStatus") or {}
            if not status.get("result"):
                detail = str(status.get("comment") or f"OBS request failed ({status.get('code', 'unknown')}).")
                raise RuntimeError(detail)
            return result.get("responseData") or {}


def _obs_unique_name(obs: _ObsSocket, preferred: str) -> str:
    existing = {
        str(item.get("inputName", "")).casefold()
        for item in obs.call("GetInputList").get("inputs", [])
        if isinstance(item, dict)
    }
    if preferred.casefold() not in existing:
        return preferred
    suffix = 2
    while f"{preferred} {suffix}".casefold() in existing:
        suffix += 1
    return f"{preferred} {suffix}"


def _scene_items(obs: _ObsSocket, scene: str) -> list[dict]:
    items = obs.call("GetSceneItemList", {"sceneName": scene}).get("sceneItems", [])
    return [item for item in items if isinstance(item, dict)]


def _remove_legacy_camo_items(obs: _ObsSocket, scene: str, items: list[dict]) -> bool:
    """Remove only old Camo scene items from JARVIS's managed scene."""
    legacy = [
        item for item in items
        if str(item.get("sourceName", "")).casefold() == _LEGACY_FACE_SOURCE.casefold()
        or "camo" in str(item.get("sourceName", "")).casefold()
    ]
    for item in legacy:
        obs.call("RemoveSceneItem", {
            "sceneName": scene,
            "sceneItemId": int(item["sceneItemId"]),
        })
    return bool(legacy)


def _droidcam_help(detail: str) -> tuple[str, str]:
    if "does not have the DroidCam OBS source loaded" in detail:
        return "Install DroidCam OBS", (
            f"{detail}\n\n"
            "The matching OBS 33 installer is in Downloads. Close OBS before running it, then reopen OBS and try again."
        )
    if "Wi-Fi mode is selected" in detail:
        return "Set DroidCam Wi-Fi IP", detail
    return "Connect DroidCam over USB", (
        f"{detail}\n\n"
        "1. Open DroidCam OBS on the phone and grant camera permission.\n"
        "2. Enable USB debugging in Android Developer options.\n"
        "3. Connect a data-capable USB cable and accept the Allow USB debugging prompt.\n"
        "4. In OBS, open DroidCam Properties, click Refresh Device List, select the phone, then Activate.\n"
        "5. Ask JARVIS to prepare the stream again."
    )


def _place_facecam(obs: _ObsSocket, scene: str, scene_item_id: int) -> None:
    video = obs.call("GetVideoSettings")
    width = max(640, int(video.get("baseWidth") or 1920))
    height = max(360, int(video.get("baseHeight") or 1080))
    box_width = max(240, round(width * 0.25))
    box_height = max(135, round(box_width * 9 / 16))
    margin = max(12, round(width * 0.015))
    obs.call("SetSceneItemEnabled", {
        "sceneName": scene,
        "sceneItemId": int(scene_item_id),
        "sceneItemEnabled": True,
    })
    obs.call("SetSceneItemTransform", {
        "sceneName": scene,
        "sceneItemId": int(scene_item_id),
        "sceneItemTransform": {
            "positionX": width - box_width - margin,
            "positionY": height - box_height - margin,
            "rotation": 0.0,
            "scaleX": 1.0,
            "scaleY": 1.0,
            "alignment": 5,
            "boundsType": "OBS_BOUNDS_SCALE_INNER",
            "boundsWidth": box_width,
            "boundsHeight": box_height,
            "boundsAlignment": 0,
        },
    })
    # OBS renders items nearer the top of the Sources list above lower items.
    obs.call("SetSceneItemIndex", {
        "sceneName": scene,
        "sceneItemId": int(scene_item_id),
        "sceneItemIndex": 0,
    })


def _add_droidcam_source(obs: _ObsSocket, scene: str) -> tuple[int | None, str]:
    """Create and activate the DroidCam OBS source over USB or Wi-Fi."""
    kinds = obs.call("GetInputKindList", {"unversioned": True}).get("inputKinds", [])
    if _DROIDCAM_KIND not in kinds:
        return None, (
            "OBS does not have the DroidCam OBS source loaded. Close OBS, run the "
            "DroidCam OBS installer that matches OBS 33, then reopen OBS."
        )

    source_name = _obs_unique_name(obs, _FACE_SOURCE)
    created = obs.call("CreateInput", {
        "sceneName": scene,
        "inputName": source_name,
        "inputKind": _DROIDCAM_KIND,
        "inputSettings": {
            "device_list": "",
            "wifi_ip": "",
            "app_port": 4747,
            "resolution_str": "1280x720",
            "enable_aduio": False,
        },
        "sceneItemEnabled": False,
    })
    scene_item_id = created.get("sceneItemId")
    try:
        obs.call("PressInputPropertiesButton", {
            "inputName": source_name,
            "propertyName": "refresh",
        })
        choices = obs.call("GetInputPropertiesListPropertyItems", {
            "inputName": source_name,
            "propertyName": "device_list",
        }).get("propertyItems", [])

        settings = _config()
        mode = str(settings.get("camera_connection") or "USB").strip().lower()
        selected = None
        input_settings = {
            "app_port": 4747,
            "resolution_str": "1280x720",
            "enable_aduio": False,
        }
        if mode == "wi-fi":
            wifi_ip = str(settings.get("wifi_ip") or "").strip()
            if not wifi_ip:
                obs.call("RemoveInput", {"inputName": source_name})
                return None, (
                    "Wi-Fi mode is selected, but no phone IP is saved. Set the IP "
                    "shown by DroidCam in Game Studio plugin settings, or switch the "
                    "phone connection to USB."
                )
            selected = next(
                (
                    item for item in choices
                    if isinstance(item, dict)
                    and str(item.get("itemValue", "")) == _DROIDCAM_WIFI_ID
                ),
                None,
            )
            input_settings.update({"device_list": _DROIDCAM_WIFI_ID, "wifi_ip": wifi_ip})
        else:
            selected = next(
                (
                    item for item in choices
                    if isinstance(item, dict)
                    and str(item.get("itemValue", "")) not in ("", _DROIDCAM_WIFI_ID)
                    and item.get("itemEnabled", True)
                ),
                None,
            )
            if selected is not None:
                input_settings.update({
                    "device_list": str(selected.get("itemValue", "")),
                    "wifi_ip": "",
                })

        if selected is None:
            obs.call("RemoveInput", {"inputName": source_name})
            return None, (
                "DroidCam OBS is loaded, but it has no phone device yet. Open the "
                "DroidCam OBS app on Android, connect the phone by USB with USB "
                "debugging enabled, then tap Allow on the phone. In OBS, use "
                "DroidCam Properties → Refresh Device List and try again."
            )

        obs.call("SetInputSettings", {
            "inputName": source_name,
            "inputSettings": input_settings,
            "overlay": True,
        })
        obs.call("PressInputPropertiesButton", {
            "inputName": source_name,
            "propertyName": "connect",
        })
        if scene_item_id is not None:
            obs.call("SetSceneItemEnabled", {
                "sceneName": scene,
                "sceneItemId": int(scene_item_id),
                "sceneItemEnabled": True,
            })
            _place_facecam(obs, scene, int(scene_item_id))
        return int(scene_item_id) if scene_item_id is not None else None, ""
    except Exception:
        try:
            obs.call("RemoveInput", {"inputName": source_name})
        except Exception:
            pass
        raise


def _prepare_stream_scene(obs: _ObsSocket) -> tuple[bool, bool, str]:
    """Ensure one scene contains a fullscreen game capture and DroidCam facecam.

    Returns (ready, changed, detail). If anything was added, the caller should
    show the new preview and wait for a second explicit start request before
    going live or recording.
    """
    changed = False
    scenes = obs.call("GetSceneList").get("scenes", [])
    scene_names = {
        str(item.get("sceneName", ""))
        for item in scenes if isinstance(item, dict)
    }
    if _STREAM_SCENE not in scene_names:
        obs.call("CreateScene", {"sceneName": _STREAM_SCENE})
        changed = True

    items = _scene_items(obs, _STREAM_SCENE)
    if _remove_legacy_camo_items(obs, _STREAM_SCENE, items):
        changed = True
        items = _scene_items(obs, _STREAM_SCENE)
    game_ready = any(
        str(item.get("inputKind", "")) == "game_capture"
        or str(item.get("sourceName", "")).casefold() == _GAME_SOURCE.casefold()
        for item in items
    )
    face_item = next(
        (
            item for item in items
            if str(item.get("sourceName", "")).casefold().startswith(_FACE_SOURCE.casefold())
        ),
        None,
    )

    if not game_ready:
        game_name = _obs_unique_name(obs, _GAME_SOURCE)
        obs.call("CreateInput", {
            "sceneName": _STREAM_SCENE,
            "inputName": game_name,
            "inputKind": "game_capture",
            "inputSettings": {"capture_mode": "any_fullscreen"},
            "sceneItemEnabled": True,
        })
        changed = True
    else:
        game_item = next(
            (
                item for item in items
                if str(item.get("inputKind", "")) == "game_capture"
                or str(item.get("sourceName", "")).casefold() == _GAME_SOURCE.casefold()
            ),
            None,
        )
        if game_item and game_item.get("sceneItemEnabled") is False:
            obs.call("SetSceneItemEnabled", {
                "sceneName": _STREAM_SCENE,
                "sceneItemId": int(game_item["sceneItemId"]),
                "sceneItemEnabled": True,
            })

    if face_item is None:
        face_item_id, detail = _add_droidcam_source(obs, _STREAM_SCENE)
        if face_item_id is None:
            return False, changed, detail
        changed = True
    else:
        face_item_id = int(face_item.get("sceneItemId", 0))
        if face_item_id:
            _place_facecam(obs, _STREAM_SCENE, face_item_id)

    current = obs.call("GetCurrentProgramScene").get("currentProgramSceneName")
    if current != _STREAM_SCENE:
        obs.call("SetCurrentProgramScene", {"sceneName": _STREAM_SCENE})
        changed = True

    detail = (
        f"Scene: {_STREAM_SCENE}\n"
        "Game capture: any fullscreen game\n"
        "Phone camera: DroidCam OBS, placed in the lower-right corner; use landscape orientation\n\n"
        "If the game is windowed, change the Game Capture source to capture its specific window. "
        "Check the OBS preview before starting; first-time scene setup does not start a stream or recording."
    )
    return True, changed, detail


def _connect(values: dict | None = None) -> _ObsSocket:
    config = values if isinstance(values, dict) else _config()
    return _ObsSocket(
        str(config.get("host") or "127.0.0.1"),
        int(str(config.get("port") or "4455")),
        str(config.get("password") or ""),
    )


def _test_connection(values: dict | None = None):
    try:
        with _connect(values) as obs:
            version = obs.call("GetVersion")
        return True, f"Connected to OBS {version.get('obsVersion', 'Studio')}"
    except Exception as exc:
        return False, str(exc)


PLUGIN_SETTINGS = {
    "namespace": _NAMESPACE,
    "title": "Game Studio — OBS connection",
    "fields": [
        {"key": "host", "label": "OBS computer (local only)", "type": "text", "default": "127.0.0.1"},
        {"key": "port", "label": "OBS WebSocket port", "type": "text", "default": "4455"},
        {"key": "password", "label": "OBS WebSocket password", "type": "password",
         "placeholder": "Set in OBS > Tools > WebSocket Server Settings"},
        {"key": "camera_connection", "label": "Phone camera connection", "type": "choice",
         "options": ["USB", "Wi-Fi"], "default": "USB"},
        {"key": "wifi_ip", "label": "DroidCam phone IP (Wi-Fi mode)", "type": "text",
         "placeholder": "IP shown in DroidCam app"},
    ],
    "action": {"label": "TEST OBS CONNECTION", "run": _test_connection},
}


PLUGIN = {
    "name": "game_studio",
    "description": (
        "Control OBS Studio recording and streaming for JARVIS Game Studio. "
        "Use when the user asks to start or stop a recording or live stream, "
        "check OBS status, list OBS scenes, switch scenes, or set up a phone "
        "face camera over game capture. When asked to stream or record a game, "
        "first prepare a fullscreen Game Capture plus a DroidCam OBS phone-camera scene. "
        "If the scene is new, show it for preview and wait for the user's next "
        "explicit start request. The user must connect their streaming account "
        "in OBS first. This plugin only connects to OBS on the same PC."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["status", "prepare_stream", "start_recording", "stop_recording", "start_stream", "stop_stream", "list_scenes", "switch_scene", "facecam_setup"],
                "description": "For a direct stream or recording request, use start_stream or start_recording; JARVIS will prepare the game-plus-DroidCam scene first. Use prepare_stream or facecam_setup to configure without going live. Starting a stream requires an explicit user request.",
            },
            "scene": {
                "type": "STRING",
                "description": "Scene name for switch_scene.",
            },
        },
        "required": ["action"],
    },
}


def _report(player, title: str, body: str):
    if player is None:
        return
    try:
        player.show_content(title, body)
    except Exception:
        pass


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        args = parameters if isinstance(parameters, dict) else {}
        action = str(args.get("action") or "status").strip().lower()
        if action not in {"status", "prepare_stream", "start_recording", "stop_recording", "start_stream", "stop_stream", "list_scenes", "switch_scene", "facecam_setup"}:
            return "I couldn't identify a supported Game Studio action."

        with _connect() as obs:
            if action in {"prepare_stream", "facecam_setup"}:
                ready, changed, detail = _prepare_stream_scene(obs)
                if not ready:
                    title, body = _droidcam_help(detail)
                    _report(player, title, body)
                    return "DroidCam is not ready yet. I put the next setup steps on screen; I did not start a stream or recording."
                _report(player, "Game Stream scene", detail)
                if changed:
                    return "I prepared the game and DroidCam scene in OBS. Check its preview; then ask me to start streaming or recording."
                return "The game and DroidCam scene is ready in OBS."

            if action == "status":
                stream = obs.call("GetStreamStatus")
                record = obs.call("GetRecordStatus")
                body = (
                    f"Streaming: {'ON' if stream.get('outputActive') else 'off'}\n"
                    f"Recording: {'ON' if record.get('outputActive') else 'off'}"
                )
                spoken = "OBS is " + ("streaming" if stream.get("outputActive") else "not streaming") + " and " + ("recording." if record.get("outputActive") else "not recording.")
                _report(player, "Game Studio status", body)
                return spoken

            if action == "start_recording":
                status = obs.call("GetRecordStatus")
                if status.get("outputActive"):
                    return "OBS is already recording."
                ready, changed, detail = _prepare_stream_scene(obs)
                if not ready:
                    title, body = _droidcam_help(detail)
                    _report(player, title, body)
                    return "DroidCam is not ready, so I did not start recording. I put the setup steps on screen."
                if changed:
                    _report(player, "Game Stream scene", detail)
                    return "I prepared the combined game and DroidCam scene. Check the OBS preview, then ask me to start recording."
                obs.call("StartRecord")
                return "OBS recording started."

            if action == "stop_recording":
                status = obs.call("GetRecordStatus")
                if not status.get("outputActive"):
                    return "OBS is not recording."
                result = obs.call("StopRecord")
                path = str(result.get("outputPath") or "")
                return f"Recording stopped and saved to {path}." if path else "OBS recording stopped."

            if action == "start_stream":
                status = obs.call("GetStreamStatus")
                if status.get("outputActive"):
                    return "OBS is already streaming."
                ready, changed, detail = _prepare_stream_scene(obs)
                if not ready:
                    title, body = _droidcam_help(detail)
                    _report(player, title, body)
                    return "DroidCam is not ready, so I did not start the stream. I put the setup steps on screen."
                if changed:
                    _report(player, "Game Stream scene", detail)
                    return "I prepared the combined game and DroidCam scene. Check the OBS preview, then ask me to start streaming."
                obs.call("StartStream")
                return "OBS stream started."

            if action == "stop_stream":
                status = obs.call("GetStreamStatus")
                if not status.get("outputActive"):
                    return "OBS is not streaming."
                obs.call("StopStream")
                return "OBS stream stopped."

            if action == "list_scenes":
                result = obs.call("GetSceneList")
                scenes = [str(item.get("sceneName", "")) for item in result.get("scenes", []) if isinstance(item, dict)]
                current = str(result.get("currentProgramSceneName") or "")
                body = "Scenes:\n" + "\n".join(f"{'▶ ' if name == current else '  '}{name}" for name in scenes)
                _report(player, "OBS scenes", body)
                return f"I found {len(scenes)} OBS scenes. The list is on screen."

            if action == "switch_scene":
                scene = str(args.get("scene") or "").strip()
                if not scene:
                    return "Tell me the name of the OBS scene to switch to."
                obs.call("SetCurrentProgramScene", {"sceneName": scene[:128]})
                return f"OBS switched to the {scene} scene."

        return "The Game Studio action completed."
    except (OSError, TimeoutError, ConnectionError) as exc:
        if isinstance(exc, ConnectionRefusedError):
            return "OBS is not listening. Start OBS, then enable its WebSocket server in Tools > WebSocket Server Settings."
        if isinstance(exc, TimeoutError):
            return "OBS did not respond in time. Check that OBS is open and its WebSocket server is enabled."
        return f"I couldn't reach OBS. Open OBS and enable its WebSocket server in Tools > WebSocket Server Settings. Details: {exc}"
    except Exception as exc:
        return f"The Game Studio action failed: {exc}"
