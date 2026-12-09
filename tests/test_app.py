from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


from fieldguide.app import SEARCH_PATH, FieldGuideServer, Settings, verify_token
from fieldguide.packs import PackError

KEY = b"k" * 32
ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "pilot" / "moscow-oblast"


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

    def test_pilot_reference_path_must_be_explicit_and_absolute(self) -> None:
        environment = {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_PILOT_REFERENCE_PACK": ""}
        with patch.dict("os.environ", environment):
            self.assertIsNone(Settings.from_env().pilot_reference_pack)
        with patch.dict("os.environ", dict(environment, FIELDGUIDE_PILOT_REFERENCE_PACK="relative")):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                Settings.from_env()
        with patch.dict("os.environ", dict(environment, FIELDGUIDE_PILOT_REFERENCE_PACK=str(PILOT))):
            self.assertEqual(Settings.from_env().pilot_reference_pack, PILOT)

    def test_library_requires_an_absolute_path_and_digest_and_excludes_pilot(self) -> None:
        key = {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY)}
        library = {"FIELDGUIDE_LIBRARY_DB": str(ROOT / "library.sqlite3"), "FIELDGUIDE_LIBRARY_SHA256": "a" * 64}
        for args in (
            {"FIELDGUIDE_LIBRARY_DB": library["FIELDGUIDE_LIBRARY_DB"]},
            {"FIELDGUIDE_LIBRARY_SHA256": library["FIELDGUIDE_LIBRARY_SHA256"]},
            {**library, "FIELDGUIDE_LIBRARY_DB": "relative.sqlite3"},
            {**library, "FIELDGUIDE_PILOT_REFERENCE_PACK": str(PILOT)},
        ):
            with self.subTest(args=args), patch.dict("os.environ", {**key, **args}, clear=True):
                with self.assertRaisesRegex(ValueError, "absolute library DB"):
                    Settings.from_env()
        with patch.dict("os.environ", {**key, **library}, clear=True):
            settings = Settings.from_env()
        self.assertIsNone(settings.pilot_reference_pack)
        self.assertEqual(settings.library_database, ROOT / "library.sqlite3")
        self.assertEqual(settings.library_sha256, "a" * 64)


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

    def test_journal_routes_are_not_part_of_the_reference_service(self) -> None:
        self.assertEqual(self.request("GET", "/v1/observations/export", authorization="Bearer " + token())[0], 404)
        self.assertEqual(self.request("GET", "/v1/observations", authorization="Bearer " + token())[0], 404)
        self.assertEqual(self.request("POST", "/v1/observations", "{}", "Bearer " + token())[0], 404)

    def test_pilot_search_is_disabled_by_default(self) -> None:
        status, _ = self.request("POST", SEARCH_PATH, "{}", "Bearer " + token())
        self.assertEqual(status, 404)


class PilotReferenceHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        settings = Settings("127.0.0.1", 0, KEY, pilot_reference_pack=PILOT)
        cls.server = FieldGuideServer(("127.0.0.1", 0), settings)
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.thread.join()

    def post(self, body, bearer, path=SEARCH_PATH):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        headers = {"Content-Type": "application/json"}
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        try:
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_search_requires_the_correct_module_scope(self) -> None:
        query = {"query": "голубика", "region": "RU-MOS"}
        for bearer, expected in (
            (None, 401), (token(aud="geo"), 401), (token(scp=["fieldguide.process"]), 403),
        ):
            with self.subTest(expected=expected), patch("fieldguide.app.PilotReference.search") as search:
                self.assertEqual(self.post(query, bearer)[0], expected)
                search.assert_not_called()

    def test_two_callers_see_the_same_cited_editorial_card(self) -> None:
        query = {"query": "Что такое земляника зеленая?", "region": "RU-MOS", "limit": 1}
        first = self.post(query, token(sub="alice"))
        second = self.post(query, token(sub="bob"))
        self.assertEqual(first, second)
        status, body = first
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertEqual(result["status"], "matches")
        self.assertNotIn("search_topics", result)
        self.assertEqual(result["pack_version"], "0.1.0")
        card, = result["items"]
        self.assertEqual(card["citation_id"], "moscow-oblast-pilot@0.1.0:content/field-notes.md#p1")
        self.assertEqual(card["page_ref"], "p1")
        self.assertEqual(card["edition"], "0.1.0 (2026)")
        self.assertIn("https://powo.science.kew.org/", card["body_markdown"])
        _, capabilities = self.post({}, token(), "/tools/capabilities")
        self.assertEqual(capabilities["result"]["features"], ["pilot_reference_search"])

    def test_missing_outside_region_and_restricted_are_not_interchangeable(self) -> None:
        for query, region, expected in (
            ("несуществующийзапрос", "RU-MOS", "insufficient_evidence"),
            ("крекеры", "RU-MOS", "insufficient_evidence"),
            ("бегунке", "RU-MOS", "insufficient_evidence"),
            ("голубика", "RU-KLU", "outside_pilot_region"),
        ):
            with self.subTest(query=query, region=region):
                status, body = self.post({"query": query, "region": region}, token())
                self.assertEqual(status, 200)
                self.assertEqual(body["result"]["status"], expected)
                self.assertEqual(body["result"]["items"], [])
                if expected == "insufficient_evidence":
                    reference = self.server.reference
                    self.assertTrue(reference.cards)
                    self.assertEqual(body["result"]["search_topics"], [card.title for card in reference.cards])
                else:
                    self.assertNotIn("search_topics", body["result"])

    def test_invalid_or_forged_arguments_are_rejected(self) -> None:
        base = {"query": "голубика", "region": "RU-MOS"}
        for arguments in (
            dict(base, risk="restricted"), dict(base, owner_id="bob"), dict(base, limit=True),
            dict(base, limit=6), dict(base, query="?!"), dict(base, query="x" * 257),
            dict(base, region="*"), {"query": "голубика"}, [],
            b'{"query":"one","query":"two","region":"RU-MOS"}',
        ):
            with self.subTest(arguments=arguments):
                status, body = self.post(arguments, token())
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], "invalid_arguments")
        oversized = {"query": "a" * 9000, "region": "RU-MOS"}
        self.assertEqual(self.post(oversized, token())[0], 413)

    def test_server_will_not_start_with_a_forged_or_synthetic_pack(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "pack"
            shutil.copytree(PILOT, staged)
            manifest = staged / "manifest.json"
            manifest.write_bytes(manifest.read_bytes() + b" ")
            for directory, message in (
                (staged, "pinned edition"), (ROOT / "fixtures" / "synthetic-pack", "pinned editorial pilot"),
            ):
                settings = Settings("127.0.0.1", 0, KEY, pilot_reference_pack=directory)
                with self.subTest(directory=directory), self.assertRaisesRegex(PackError, message):
                    FieldGuideServer(("127.0.0.1", 0), settings)

    def test_camp_basics_serves_an_authenticated_offline_card(self) -> None:
        settings = Settings("127.0.0.1", 0, KEY, pilot_reference_pack=ROOT / "pilot" / "camp-basics")
        with FieldGuideServer(("127.0.0.1", 0), settings) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            try:
                query = json.dumps({"query": "поплавочная снасть", "region": "RU-MOS"})
                conn.request("POST", SEARCH_PATH, body=query, headers={
                    "Content-Type": "application/json", "Authorization": "Bearer " + token(),
                })
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                data = json.loads(response.read())["result"]
                self.assertEqual(data["pack_id"], "camp-basics-pilot")
                item, = data["items"]
                self.assertEqual(item["citation_id"], "camp-basics-pilot@0.3.0:content/cards.md#p3")
                self.assertIn("mass.gov", item["body_markdown"])
                morse_query = json.dumps({"query": "как выучить азбуку морзе", "region": "RU-MOS"})
                conn.request("POST", SEARCH_PATH, body=morse_query, headers={
                    "Content-Type": "application/json", "Authorization": "Bearer " + token(),
                })
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                morse, = json.loads(response.read())["result"]["items"]
                self.assertEqual(morse["citation_id"], "camp-basics-pilot@0.3.0:content/morse.md#p2")
                self.assertIn("Фарнсворта", morse["body_markdown"])
                herbal_query = json.dumps({"query": "отвары и настойки", "region": "RU-MOS"})
                conn.request("POST", SEARCH_PATH, body=herbal_query, headers={
                    "Content-Type": "application/json", "Authorization": "Bearer " + token(),
                })
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                herbal, = json.loads(response.read())["result"]["items"]
                self.assertEqual(herbal["citation_id"], "camp-basics-pilot@0.3.0:content/herbal.md#p1")
                self.assertIn("растворителем", herbal["body_markdown"])
            finally:
                conn.close()
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
