import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from miniapp_http import PanelError, make_app


HEADER = "X-Telegram-Init-Data"
TOKEN = "123:test"


def signed(uid=42, timestamp=None):
    fields = {
        "user": json.dumps({"id": uid, "first_name": "А + Б"}, ensure_ascii=False),
        "signature": "a-b_c",
        "auth_date": str(int(time.time()) if timestamp is None else timestamp),
        "start_param": "",
    }
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    data = "\n".join(sorted(f"{k}={v}" for k, v in fields.items()))
    fields["hash"] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = Mock(return_value={"running": True})
        self.act = AsyncMock(return_value={"ok": True})
        self.client = await self.open_client("/sub/panel/")
        self.headers = {HEADER: signed()}

    async def open_client(self, prefix):
        app = make_app(TOKEN, 42, self.state, self.act, prefix)
        client = TestClient(TestServer(app))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def test_valid(self):
        response = await self.client.get("/sub/panel/api/state", headers=self.headers)
        self.assertEqual(await response.json(), {"running": True})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = {"action": "start"}
        response = await self.client.post("/sub/panel/api/action", json=payload, headers=self.headers)
        self.assertEqual(await response.json(), {"ok": True})
        self.act.assert_awaited_once_with(payload)

    async def test_denied(self):
        valid = signed()
        now = int(time.time())
        for headers, status in [
            ({}, 401), ({HEADER: signed(41)}, 403), ({HEADER: signed("42")}, 401),
            ({HEADER: signed(timestamp=now-3601)}, 401),
            ({HEADER: signed(timestamp=now+35)}, 401),
            ({HEADER: valid.replace("a-b_c", "a-b_d")}, 401),
            ({HEADER: "user=ignored&" + valid}, 401),
            ({HEADER: "hash=ignored&" + valid}, 401),
            ([(HEADER, valid), (HEADER, valid)], 401),
        ]:
            for method, route in [("GET", "state"), ("POST", "action")]:
                response = await self.client.request(method, "/sub/panel/api/" + route, headers=headers)
                self.assertEqual(response.status, status)
                self.assertIn("error", await response.json())
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.state.assert_not_called()
        self.act.assert_not_awaited()

    async def test_bad_body(self):
        for body, mime, status in [
            ("{}", "text/plain", 415), ("[]", "application/json", 400),
            ('{"a":1,"a":2}', "application/json", 400),
            ('{"a":NaN}', "application/json", 400),
            ("{", "application/json", 400), (" " * 17000 + "{}", "application/json", 413),
        ]:
            response = await self.client.post("/sub/panel/api/action", data=body,
                                              headers={**self.headers, "Content-Type": mime})
            self.assertEqual(response.status, status)
            self.assertIn("error", await response.json())
        self.act.assert_not_awaited()

    async def test_errors(self):
        self.act.side_effect = PanelError("Уже запущен", status=409)
        response = await self.client.post("/sub/panel/api/action", json={}, headers=self.headers)
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {"error": "Уже запущен"})
        self.state.side_effect = RuntimeError(TOKEN)
        response = await self.client.get("/sub/panel/api/state", headers=self.headers)
        self.assertEqual(response.status, 500)
        self.assertNotIn(TOKEN, (await response.json())["error"])

    async def test_static(self):
        root = await self.open_client("/")
        with tempfile.TemporaryDirectory() as folder, patch("miniapp_http._STATIC", Path(folder)):
            for name in ("index.html", "app.js", "app.css", "night.webp", "private.txt"):
                (Path(folder) / name).write_bytes(name.encode())
            for client, prefix in [(root, "/"), (self.client, "/sub/panel/")]:
                for name in ("", "index.html", "app.js", "app.css", "night.webp"):
                    response = await client.get(prefix + name)
                    self.assertEqual(await response.read(), (name or "index.html").encode())
                    self.assertIn("https://web.telegram.org", response.headers["Content-Security-Policy"])
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                self.assertEqual((await client.get(prefix + "private.txt")).status, 404)
        self.assertEqual((await self.client.get("/api/state")).status, 404)
