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
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from fieldguide.app import EXPORT_PATH, EXPORT_SCOPE, SEARCH_PATH, FieldGuideServer, Settings, verify_token
from fieldguide.geo_context import GeoTrack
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

    def test_export_database_must_be_explicit_and_absolute(self) -> None:
        with patch.dict("os.environ", {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_OBSERVATION_DB": ""}):
            self.assertIsNone(Settings.from_env().observation_db)
        with patch.dict("os.environ", {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_OBSERVATION_DB": "relative"}):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                Settings.from_env()

    def test_pilot_reference_path_must_be_explicit_and_absolute(self) -> None:
        environment = {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_PILOT_REFERENCE_PACK": ""}
        with patch.dict("os.environ", environment):
            self.assertIsNone(Settings.from_env().pilot_reference_pack)
        with patch.dict("os.environ", dict(environment, FIELDGUIDE_PILOT_REFERENCE_PACK="relative")):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                Settings.from_env()
        with patch.dict("os.environ", dict(environment, FIELDGUIDE_PILOT_REFERENCE_PACK=str(PILOT))):
            self.assertEqual(Settings.from_env().pilot_reference_pack, PILOT)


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

    def test_journal_export_is_disabled_by_default(self) -> None:
        status, _ = self.request("GET", EXPORT_PATH, authorization="Bearer " + token(scp=[EXPORT_SCOPE]))
        self.assertEqual(status, 404)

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
            (None, 401), (token(aud="geo"), 401), (token(scp=[EXPORT_SCOPE]), 403),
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
                (staged, "pinned edition"), (ROOT / "fixtures" / "synthetic-pack", "Moscow Oblast pilot"),
            ):
                settings = Settings("127.0.0.1", 0, KEY, pilot_reference_pack=directory)
                with self.subTest(directory=directory), self.assertRaisesRegex(PackError, message):
                    FieldGuideServer(("127.0.0.1", 0), settings)


class JournalExportHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        database = Path(temporary.name) / "observations.sqlite"
        cls.server = FieldGuideServer(("127.0.0.1", 0), Settings("127.0.0.1", 0, KEY, database))
        cls.addClassCleanup(cls.server.server_close)
        with Image.new("RGB", (18, 10), "red") as image:
            raw = BytesIO()
            image.save(raw, "JPEG", comment=b"PRIVATE_COMMENT")
        cls.data = {}
        for subject in ("alice", "bob"):
            note = cls.server.journal.create(owner=subject, title=f"{subject} note")
            photo = cls.server.journal.add_photo(note.id, owner=subject, revision=1, raw=raw.getvalue())
            cls.server.journal.bind_geo(
                note.id, owner=subject, revision=2, track=GeoTrack(f"{subject}-track", subject=subject),
            )
            cls.data[subject] = (note, photo)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.thread.join()

    def export(self, bearer=None, *, path=EXPORT_PATH, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        headers = dict(headers or {})
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        try:
            connection.request("GET", path, body=body, headers=headers)
            result = connection.getresponse()
            return result.status, result.headers, result.read()
        finally:
            connection.close()

    def test_each_signed_subject_gets_only_its_own_archive(self) -> None:
        for owner, other in (("alice", "bob"), ("bob", "alice")):
            with self.subTest(owner=owner):
                bearer = token(sub=owner, scp=[EXPORT_SCOPE])
                status, headers, data = self.export(bearer, headers={"X-Owner-Id": other})
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "application/zip")
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertEqual(int(headers["Content-Length"]), len(data))
                note, photo = self.data[owner]
                expected = f"photos/{note.id}/{photo.id}.jpg"
                with ZipFile(BytesIO(data)) as archive:
                    self.assertCountEqual(archive.namelist(), ["journal.json", expected])
                    row, = json.loads(archive.read("journal.json"))["observations"]
                    self.assertEqual(row["id"], note.id)
                    self.assertNotIn("geo", row)
                    self.assertNotIn(b"PRIVATE_COMMENT", archive.read(expected))

    def test_export_requires_valid_signature_audience_expiry_and_scope(self) -> None:
        unsigned, signature = token(sub="alice", scp=[EXPORT_SCOPE]).rsplit(".", 1)
        tampered = f"{unsigned}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"
        for bearer in (None, tampered, token(aud="geo", scp=[EXPORT_SCOPE]),
                       token(exp=int(time.time()) - 1, scp=[EXPORT_SCOPE])):
            with self.subTest(bearer=bearer), patch.object(self.server.journal, "export_journal") as export:
                self.assertEqual(self.export(bearer)[0], 401)
                export.assert_not_called()
        self.assertEqual(self.export(token())[0], 403)

    def test_export_rejects_arguments_and_refuses_busy_or_over_limit(self) -> None:
        bearer = token(sub="alice", scp=[EXPORT_SCOPE])
        self.assertEqual(self.export(bearer, path=EXPORT_PATH + "?owner_id=bob")[0], 400)
        self.assertEqual(self.export(bearer, body=b'{"owner_id":"bob"}')[0], 400)
        with self.server.export_slot:
            self.assertEqual(self.export(bearer)[0], 503)
        with patch("fieldguide.observations.MAX_EXPORT_OBSERVATIONS", 0):
            status, headers, body = self.export(bearer)
        self.assertEqual(status, 413)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(json.loads(body)["error"]["code"], "export_limit")
        self.assertEqual(self.export(bearer)[0], 200)


if __name__ == "__main__":
    unittest.main()
