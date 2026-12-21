"""Real FieldGuide HTTP and SQLite; only the local inference provider is simulated."""

from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from fieldguide.app import FieldGuideServer, Settings
from fieldguide.inference import InferenceError, Ollama
from fieldguide.library import build_library, file_sha256
from test_app import KEY, encoded, token
from test_library import FIXTURE


EMBED_MODEL = "embed:fixture"
EMBED_DIGEST = "1" * 64
CHAT_MODEL = "chat:fixture"
MORSE = "fieldguide-smoke:morse#sos"


@contextmanager
def serving(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class ProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.respond(None)

    def do_POST(self):
        self.respond(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

    def respond(self, payload):
        self.server.calls.append((self.path, payload, self.headers.get("Authorization")))
        override = self.server.overrides.get(self.path)
        if override is not None:
            status, headers, response = override() if callable(override) else override
        elif self.path == "/api/tags":
            status, headers, response = 200, {}, {"models": [{"name": EMBED_MODEL, "digest": EMBED_DIGEST}]}
        elif self.path == "/api/embed":
            status, headers, response = 200, {}, {"model": EMBED_MODEL, "embeddings": [
                [0, 1] if "Длительность сигналов" in text else [1, 0] for text in payload["input"]
            ]}
        elif self.path in {"/api/chat", "/v1/chat/completions"}:
            query = json.loads(payload["messages"][1]["content"])["question"]
            message = {"content": json.dumps({"evidence_ids": [] if "принтер" in query else [1]})}
            status, headers, response = 200, {}, (
                {"model": CHAT_MODEL, "message": message} if self.path == "/api/chat" else {"choices": [{"message": message}]}
            )
        else:
            status, headers, response = 404, {}, {}
        raw = response if isinstance(response, bytes) else json.dumps(response).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)


class LibraryHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.provider = cls.enterClassContext(serving(ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)))
        cls.provider.calls, cls.provider.overrides = [], {}
        cls.origin = f"http://127.0.0.1:{cls.provider.server_port}"
        cls.database = cls.root / "library.sqlite3"
        corpus = cls.root / "admitted.json"
        data = json.loads(FIXTURE.read_bytes())
        sections = data["sources"][0]["sections"]
        sections[1]["region"] = "RU-MOS"
        sections.append({**sections[0], "id": "reference-only", "title": "Архивное примечание", "answer_mode": "reference_only",
                         "text": "Контрольный закрытый для модели абзац."})
        corpus.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        manifest_hash = file_sha256(corpus)
        completed = subprocess.run([
            sys.executable, "-B", "-m", "fieldguide.library", "--manifest", str(corpus),
            "--manifest-sha256", manifest_hash, "--output", str(cls.database),
            "--ollama-url", cls.origin, "--embedding-model", EMBED_MODEL,
            "--embedding-digest", EMBED_DIGEST, "--dimensions", "2",
        ], check=True, capture_output=True, text=True, timeout=15)
        cls.receipt = json.loads(completed.stdout)
        cls.digest = file_sha256(cls.database)
        if cls.receipt != {"path": str(cls.database), "sha256": cls.digest, "bytes": cls.database.stat().st_size,
                           "manifest_sha256": manifest_hash, "embedding_digest": EMBED_DIGEST}:
            raise AssertionError("CLI receipt does not pin the actual artifact and inputs")
        cls.build_calls = list(cls.provider.calls)

    def setUp(self):
        self.provider.calls.clear()
        self.provider.overrides.clear()

    @contextmanager
    def module(self, **overrides):
        env = {"BUNKER_MODULE_SIGNING_KEY": encoded(KEY), "FIELDGUIDE_LIBRARY_DB": str(self.database),
               "FIELDGUIDE_LIBRARY_SHA256": self.digest, "FIELDGUIDE_OLLAMA_URL": self.origin,
               "FIELDGUIDE_CHAT_MODEL": CHAT_MODEL, **overrides}
        with patch.dict(os.environ, env, clear=True):
            config = Settings.from_env()
        with serving(FieldGuideServer(("127.0.0.1", 0), config)) as server:
            yield server.server_port

    def post(self, port, query="как позвать на помощь", *, scope=None, region="RU", route="/tools/search", **args):
        payload = ({"query": query, "region": region, **args} if route == "/tools/search"
                   else {"region": region, **args} if route == "/tools/catalog" else args)
        headers = {"Content-Type": "application/json"}
        if scope != "anonymous":
            headers["Authorization"] = "Bearer " + (token() if scope is None else token(scp=[scope]))
        conn = HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            conn.request("POST", route, body=json.dumps(payload), headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_cli_builds_a_complete_readonly_artifact(self):
        self.assertEqual([call[0] for call in self.build_calls], ["/api/tags", "/api/embed", "/api/tags"])
        self.assertEqual(self.build_calls[1][1]["model"], EMBED_MODEL)
        self.assertEqual(len(self.build_calls[1][1]["input"]), 3)
        self.assertIs(self.build_calls[1][1]["truncate"], False)
        with self.module() as port:
            status, body = self.post(port, route="/tools/capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["features"], ["library_search", "hybrid_search", "library_catalog", "grounded_answers"])
        self.assertEqual(file_sha256(self.database), self.digest)

    def test_catalog_and_card_without_inference(self):
        with self.module() as port:
            status, body = self.post(port, route="/tools/catalog", region="RU")
            self.assertEqual(status, 200)
            catalog = body["result"]
            self.assertEqual(catalog["total"], 2)
            self.assertEqual(catalog["generation_sha256"], self.digest)
            self.assertTrue(all("body_markdown" not in item for item in catalog["items"]))
            self.assertEqual(self.post(port, route="/tools/catalog", region="RU-MOS")[1]["result"]["total"], 3)
            self.assertEqual(self.post(port, route="/tools/catalog", topic="missing")[1]["result"]["total"], 0)
            for route, args in (("/tools/catalog", {}),
                                ("/tools/card", {"citation": MORSE, "generation_sha256": self.digest})):
                self.assertEqual(self.post(port, route=route, scope="anonymous", **args)[0], 401)
                self.assertEqual(self.post(port, route=route, scope="fieldguide.edit", **args)[0], 403)
            self.assertEqual(self.post(port, route="/tools/catalog", offset=True)[0], 400)
            status, body = self.post(port, route="/tools/card", citation=MORSE, generation_sha256=self.digest)
            self.assertEqual(status, 200)
            self.assertEqual(body["result"]["citation_id"], MORSE)
            self.assertTrue(body["result"]["body_markdown"])
            self.assertEqual(self.post(port, route="/tools/card", citation=MORSE, generation_sha256="0"*64)[0], 404)
        self.assertEqual(self.provider.calls, [])

    def test_search_can_skip_chat(self):
        with self.module() as port:
            status, body = self.post(port, include_answer=False)
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertEqual(result["generation_sha256"], self.digest)
        self.assertTrue(result["answer_available"])
        self.assertNotIn("answer", result)
        self.assertNotIn("/api/chat", [call[0] for call in self.provider.calls])

    def test_hybrid_search_linked_citations_do_not_expose_region_or_restricted_text(self):
        for alternate in (False, True):
            with self.subTest(openai=alternate):
                self.provider.calls.clear()
                with self.module(FIELDGUIDE_CHAT_URL=self.origin if alternate else "") as port:
                    code, payload = self.post(port, 'как позвать на помощь " OR *', region="RU-IVA")
                self.assertEqual(code, 200)
                result = payload["result"]
                self.assertEqual((result["search_mode"], result["answer_status"]), ("hybrid", "grounded"))
                item, = result["items"]
                answer, = result["answer"]["passages"]
                self.assertEqual(answer, {"citation_id": MORSE, "text": item["body_markdown"]})
                self.assertEqual(item["page_ref"], "Сигнал бедствия")
                self.assertEqual(self.provider.calls[-1][0], "/v1/chat/completions" if alternate else "/api/chat")
                self.assertTrue(all(headers is None for _, _, headers in self.provider.calls))
                request = self.provider.calls[-1][1]
                self.assertNotIn("tools", request)
                self.assertEqual(json.loads(request["messages"][1]["content"])["sources"], {"1": answer["text"]})

    def test_auth_and_input_guards_run_before_inference(self):
        with self.module() as port:
            for args, status in (({"scope": "anonymous"}, 401), ({"scope": "fieldguide.edit"}, 403),
                                 ({"query": "***"}, 400), ({"query": "q" * 257}, 400),
                                 ({"region": "*"}, 400), ({"limit": True}, 400),
                                 ({"limit": 6}, 400), ({"allow_restricted": True}, 400)):
                with self.subTest(args=args):
                    self.assertEqual(self.post(port, **args)[0], status)
        self.assertEqual(self.provider.calls, [])

    def test_stop_words_alone_do_not_query_models(self):
        with self.module() as port:
            status, body = self.post(port, "как и на")
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["status"], "insufficient_evidence")
        self.assertNotIn("answer", body["result"])
        self.assertEqual(self.provider.calls, [])

    def test_missing_or_malformed_evidence_never_becomes_a_claim(self):
        with self.module() as port:
            for response in (None, b"not JSON", {"model": "other", "message": {"content": '{"evidence_ids":[1]}'}},
                             *({"model": CHAT_MODEL, "message": {"content": json.dumps(case)}} for case in (
                                 [], {"evidence_ids": [True]}, {"evidence_ids": [3]}, {"evidence_ids": "1"},
                                 {"evidence_ids": [1, 1, 1, 1]}, {"evidence_ids": [], "answer": "invented"},
                             ))):
                with self.subTest(response=response):
                    if response is not None:
                        self.provider.overrides["/api/chat"] = (200, {}, response)
                    status, body = self.post(port, "как настроить принтер")
                    self.assertEqual(status, 200)
                    result = body["result"]
                    self.assertEqual(result["status"], "insufficient_evidence")
                    self.assertNotIn("answer", result)
                    self.assertEqual(result["items"], [])
                    self.assertEqual(result["answer_status"], "insufficient_evidence" if response is None else "model_unavailable")

    def test_inference_failures_keep_lexical_search_and_never_follow_redirects(self):
        tags, embed, chat = "/api/tags", "/api/embed", "/api/chat"
        scenarios = (
            (tags, (200, {}, {"models": [{"name": EMBED_MODEL, "digest": "2" * 64}]})),
            (tags, (302, {"Location": self.origin + "/must-not-follow"}, {})),
            (tags, (200, {}, [])), (embed, (200, {}, {"model": EMBED_MODEL, "embeddings": [[1]]})),
            (embed, (200, {}, {"model": EMBED_MODEL, "embeddings": []})), (embed, (503, {}, {})),
        )
        # An invalid proxy must be ignored by the real inference client.
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}), self.module() as port:
            for path, response in scenarios:
                with self.subTest(path=path, response=response):
                    self.provider.calls.clear()
                    self.provider.overrides.clear()
                    self.provider.overrides.update({path: response, chat: (503, {}, {})})
                    code, body = self.post(port, "сигнал SOS")
                    self.assertEqual(code, 200)
                    result = body["result"]
                    self.assertEqual(result["search_mode"], "lexical_fallback")
                    self.assertEqual(result["answer_status"], "model_unavailable")
                    self.assertEqual([item["citation_id"] for item in result["items"]], [MORSE])
                    self.assertNotIn("answer", result)
                    self.assertNotIn("/must-not-follow", [path for path, _, _ in self.provider.calls])

    def test_backpressure_and_scope_for_optional_model(self):
        local = Ollama(self.origin)
        with self.module(FIELDGUIDE_CHAT_MODEL="") as port:
            with local.slot(), local.slot():
                with self.assertRaisesRegex(InferenceError, "busy"):
                    with local.slot():
                        self.fail("third inference slot admitted")
                self.assertEqual(self.post(port, "сигнал SOS")[1]["result"]["search_mode"], "lexical_fallback")
            related = self.post(port)[1]["result"]
        self.assertEqual(related["answer_status"], "disabled")
        self.assertEqual(related["related_items"][0]["citation_id"], MORSE)
        self.assertNotIn("/api/chat", [call[0] for call in self.provider.calls])

    def test_changed_generation_returns_503_before_touching_models(self):
        target = self.root / "replace.sqlite3"
        target.write_bytes(self.database.read_bytes())
        with self.module(FIELDGUIDE_LIBRARY_DB=str(target)) as port:
            target.rename(self.root / "old.sqlite3")
            status, error = self.post(port, "SOS")
        self.assertEqual(status, 503)
        self.assertEqual(error["error"]["code"], "library_unavailable")
        self.assertEqual(self.provider.calls, [])

    def test_digest_change_during_batched_build_never_publishes_partial_artifact(self):
        source = self.root / "multi-batch.json"
        data = json.loads(FIXTURE.read_bytes())
        original = data["sources"][0]["sections"][0]
        data["sources"][0]["sections"] = [{**original, "id": f"section-{n}"} for n in range(33)]
        source.write_text(json.dumps(data), encoding="utf-8")
        output = self.root / "must-not-exist.sqlite3"
        def changing_digest():
            first = sum(call[0] == "/api/tags" for call in self.provider.calls) == 1
            return 200, {}, {"models": [{"name": EMBED_MODEL, "digest": EMBED_DIGEST if first else "0" * 64}]}
        self.provider.overrides["/api/tags"] = changing_digest
        with self.assertRaisesRegex(InferenceError, "pinned embedding model"):
            build_library(source, file_sha256(source), output, EMBED_MODEL, EMBED_DIGEST, 2, Ollama(self.origin))
        self.assertEqual([len(payload["input"]) for path, payload, _ in self.provider.calls if path == "/api/embed"], [32, 1])
        self.assertFalse(output.exists())
