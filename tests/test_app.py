from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import threading
import time
import unittest
from unittest.mock import patch

from fieldguide.app import FieldGuideServer, Settings, verify_token

KEY = b"k" * 32


def encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def token(**overrides: object) -> str:
    now = int(time.time())
    claims = {
        "iss": "bunker-core", "aud": "fieldguide", "sub": "user-a", "sid": "session-a",
        "jti": "token-a", "scp": ["fieldguide.read"], "iat": now, "exp": now + 120,
    }
    claims.update(overrides)
    header = encoded(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    unsigned = f"{header}.{encoded(json.dumps(claims).encode())}"
    signature = hmac.new(KEY, unsigned.encode(), hashlib.sha256).digest()
    return f"{unsigned}.{encoded(signature)}"


class SettingsTests(unittest.TestCase):
    def test_requires_module_key(self) -> None:
        with patch.dict("os.environ", {"BUNKER_MODULE_SIGNING_KEY": ""}):
            with self.assertRaises(ValueError):
                Settings.from_env()

    def test_loads_valid_key(self) -> None:
        with patch.dict("os.environ", {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_LISTEN_PORT": "8100"}):
            settings = Settings.from_env()
        self.assertEqual(settings.signing_key, KEY)
        self.assertEqual(settings.port, 8100)


class AuthTests(unittest.TestCase):
    def test_accepts_core_token(self) -> None:
        claims = verify_token(token(), KEY, "fieldguide.read")
        self.assertEqual(claims["sub"], "user-a")

    def test_rejects_bad_signature_audience_expiry_and_identity(self) -> None:
        for candidate in (
            token()[:-2] + "xx",
            "не-токен",
            token(aud="geo"),
            token(exp=int(time.time()) - 1),
            token(sub=""),
        ):
            with self.subTest(candidate=candidate[:25]), self.assertRaises(ValueError):
                verify_token(candidate, KEY, "fieldguide.read")

    def test_rejects_missing_scope(self) -> None:
        with self.assertRaises(PermissionError):
            verify_token(token(scp=["fieldguide.edit"]), KEY, "fieldguide.read")


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = FieldGuideServer(("127.0.0.1", 0), Settings("127.0.0.1", 0, KEY))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method: str, path: str, body: str | None = None, authorization: str | None = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        headers = {"Content-Type": "application/json"}
        if authorization:
            headers["Authorization"] = authorization
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_readiness(self) -> None:
        status, body = self.request("GET", "/health/ready")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ready", "module": "fieldguide"})

    def test_tool_requires_caller_token_and_scope(self) -> None:
        self.assertEqual(self.request("POST", "/tools/capabilities", "{}")[0], 401)
        self.assertEqual(self.request("POST", "/tools/capabilities", "{}", "Bearer " + token(scp=["fieldguide.edit"]))[0], 403)

    def test_tool_returns_honest_empty_capabilities(self) -> None:
        status, body = self.request("POST", "/tools/capabilities", "{}", "Bearer " + token())
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "result": {"module": "fieldguide", "status": "degraded", "features": []}})

    def test_tool_rejects_arguments_outside_schema(self) -> None:
        status, body = self.request("POST", "/tools/capabilities", '{"owner_id":"user-b"}', "Bearer " + token())
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
