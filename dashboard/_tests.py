"""Focused tests for native phone pairing and call-command delivery.

Run with: python -m unittest dashboard._tests
"""

import asyncio
import time
import unittest

import httpx

from dashboard.server import DashboardServer
from plugins.phone_link import run as run_phone_link


class _FakeWebSocket:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


class PhoneLinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = DashboardServer()
        self.server._loop = asyncio.get_running_loop()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.server.app),
            base_url="http://test",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_pairing_creates_device_session_and_incoming_call(self):
        pin = self.server.new_key()
        response = await self.client.post("/api/phone/pair", json={"pin": pin})
        self.assertEqual(response.status_code, 200)
        paired = response.json()
        self.assertTrue(paired["device_token"])
        self.assertNotIn(pin, self.server._pending_keys)

        login = await self.client.post(
            "/api/device-login",
            json={"device_token": paired["device_token"]},
        )
        self.assertEqual(login.status_code, 200)
        token = login.json()["token"]

        incoming = await self.client.post(
            "/api/phone/event",
            headers={"Authorization": f"Bearer {token}"},
            json={"event": "incoming", "call_id": "call-1", "caller": "Alex"},
        )
        self.assertEqual(incoming.status_code, 200)
        self.assertEqual(
            self.server.active_phone_call(),
            {"call_id": "call-1", "caller": "Alex", "state": "ringing"},
        )
        self.assertIn("Incoming call", self.server._command_queue.get_nowait())

    async def test_eight_character_remote_key_logs_in(self):
        pin = self.server.new_key()
        self.assertEqual(len(pin), 8)
        login_page = await self.client.get("/login")
        self.assertIn('maxlength="8"', login_page.text)
        self.assertIn("no-store", login_page.headers.get("cache-control", ""))

        response = await self.client.post("/login", json={"pin": pin})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["token"])
        self.assertNotIn(pin, self.server._pending_keys)

    async def test_call_request_reaches_connected_dashboard(self):
        websocket = _FakeWebSocket()
        self.server._clients.add(websocket)

        result = await asyncio.to_thread(
            run_phone_link,
            {"action": "call", "target": "+233551234567"},
        )

        self.assertIn("tap the link", result)
        self.assertIn({
            "type": "phone_action",
            "action": "call",
            "target": "+233551234567",
        }, websocket.messages)
        self.assertFalse(any(
            message.get("type") == "phone_action"
            for message in self.server._history
        ))

    async def test_voice_answer_reaches_paired_phone_poll(self):
        self.server._tokens["test"] = time.time()
        self.server._phone_last_seen = time.time()
        self.server._phone_active_call = {
            "call_id": "call-2",
            "caller": "Alex",
            "state": "ringing",
        }
        pending = asyncio.create_task(
            self.client.get("/api/phone/next", headers={"Authorization": "Bearer test"})
        )
        await asyncio.sleep(0.02)

        result = await asyncio.to_thread(run_phone_link, {"action": "answer"})
        response = await pending

        self.assertIn("answer request", result)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["command"], {
            "action": "answer",
            "call_id": "call-2",
        })

    async def test_revoking_devices_disconnects_phone_and_discards_commands(self):
        self.server._tokens.update({"owner": time.time(), "phone": time.time()})
        self.server._device_sessions["device"] = {"session_key": "pair-key"}
        self.server._phone_last_seen = time.time()
        self.server._phone_active_call = {
            "call_id": "call-3",
            "caller": "Alex",
            "state": "ringing",
        }
        self.server._phone_command_queue.put_nowait({"action": "answer"})

        response = await self.client.post(
            "/api/revoke-devices",
            headers={"Authorization": "Bearer owner"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.server.phone_is_connected())
        self.assertEqual(self.server.active_phone_call(), {})
        self.assertTrue(self.server._phone_command_queue.empty())
        self.assertNotIn("phone", self.server._tokens)
        self.assertIn("owner", self.server._tokens)


if __name__ == "__main__":
    unittest.main()
