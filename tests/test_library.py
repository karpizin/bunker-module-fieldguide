from contextlib import nullcontext
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fieldguide.inference import InferenceError, Ollama, normalize
from fieldguide.library import CATALOG_PAGE_SIZE, LibrarySearch, build_library, file_sha256, main


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "library-smoke.json"
MODEL_DIGEST = "a" * 64


class TestInference:
    choices = [1]
    offline = False
    mismatch = False

    def slot(self):
        return nullcontext()

    def check_model(self, model, digest):
        if self.offline or self.mismatch or model != "embed:test" or digest != MODEL_DIGEST:
            raise InferenceError("embedding unavailable")

    def embed(self, model, texts, dimension, *, build=False):
        return [normalize([0, 1] if "Длительность сигналов" in text else [1, 0], dimension) for text in texts]

    def select_evidence(self, model, query, passages):
        self.passages = passages
        return self.choices


class LibraryTest(unittest.TestCase):
    def setUp(self):
        working = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(working) / "library.sqlite3"
        self.manifest = Path(working) / "manifest.json"
        self.manifest.write_bytes(FIXTURE.read_bytes())
        self.model = TestInference()

    def build(self, *, digest=None, allow_internal=False):
        return build_library(self.manifest, digest or file_sha256(self.manifest), self.database,
                             "embed:test", MODEL_DIGEST, 2, self.model, allow_internal=allow_internal)

    def load(self, chat="chat:test", *, allow_internal=False):
        return LibrarySearch.load(self.database, file_sha256(self.database), self.model, chat,
                                  allow_internal=allow_internal)

    def test_local_wikipedia_links_are_separate_from_evidence(self):
        doc = json.loads(self.manifest.read_bytes())
        link = {"page_ref": doc["sources"][0]["sections"][0]["page_ref"],
                "source_path": "/content/wikipedia_ru_all_2026-01/Код Морзе",
                "title": "Код Морзе — Википедия", "language": "ru"}
        doc.update(distribution="internal", local_wikipedia=[link])
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build(allow_internal=True)
        guide = self.load(allow_internal=True)
        result = guide.search("сигнал SOS", "RU")
        card = result["items"][0]
        related, = card["related_wikipedia"]
        self.assertEqual(related["title"], link["title"])
        self.assertEqual(related["language"], link["language"])
        self.assertEqual(related["source_path"], link["source_path"])
        viewer = urlsplit(related["viewer_url"])
        self.assertEqual((viewer.netloc, viewer.path), ("", "/wiki/article"))
        self.assertEqual(parse_qs(viewer.query), {"path": [link["source_path"]]})
        self.assertNotIn(link["title"], "".join(self.model.passages))
        self.assertEqual(card["body_markdown"], doc["sources"][0]["sections"][0]["text"])
        without_chat = self.load(chat=None, allow_internal=True).search("как позвать на помощь", "RU")
        self.assertEqual(without_chat["related_items"][0]["related_wikipedia"], [related])
        self.assertEqual(guide.card(card["citation_id"], guide.digest)["related_wikipedia"], [related])

    def test_catalog_pagination_covers_source_without_repeated_cards(self):
        doc = json.loads(self.manifest.read_bytes())
        source = doc["sources"][0]
        template = source["sections"][0]
        source["sections"] = [dict(template, id=f"card-{index}", region="RU")
                              for index in range(CATALOG_PAGE_SIZE + 3)]
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build()
        guide = self.load()
        self.model.offline = True
        first = guide.catalog("RU", source["id"])
        second = guide.catalog("RU", source["id"], first["next_offset"])
        self.assertEqual(first["total"], CATALOG_PAGE_SIZE + 3)
        self.assertEqual(len(first["items"]), CATALOG_PAGE_SIZE)
        self.assertEqual(len(second["items"]), 3)
        self.assertEqual(second["previous_offset"], 0)
        self.assertIsNone(second["next_offset"])
        ids = [card["citation_id"] for card in first["items"] + second["items"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(guide.catalog("US", source["id"])["items"], [])
        self.assertEqual(guide.card(ids[-1], guide.digest)["body_markdown"], template["text"])

    def test_local_wikipedia_rejects_release_and_invalid_links(self):
        doc = json.loads(self.manifest.read_bytes())
        link = {"page_ref": doc["sources"][0]["sections"][0]["page_ref"],
                "source_path": "/content/wikipedia_en_all_2026-01/Morse_code",
                "title": "Morse code", "language": "en"}
        cases = (
            (False, [link], "explicitly internal corpus"),
            (True, [dict(link, page_ref="missing")], "missing or ambiguous"),
            (True, [link, link], "duplicate"),
            (True, [dict(link, language="english")], "invalid article language"),
            *((True, [dict(link, source_path=path)], "invalid local Wikipedia article path")
              for path in ("https://example.test/article", "//example.test/content/wikipedia_en/title",
                           "/content/wikipedia_en/../private", "/content/wikipedia_en/a%2Fb",
                           "/content/wikipedia_en/page?redirect=x", "/content/wikipedia_en/page#id",
                           "/content/wikipedia_en//page", "/content/not_wikipedia/page")),
        )
        for internal, links, message in cases:
            with self.subTest(internal=internal, links=links):
                payload = dict(doc, local_wikipedia=links)
                if internal:
                    payload["distribution"] = "internal"
                self.manifest.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    self.build(allow_internal=internal)
                self.assertFalse(self.database.exists())

    def test_paraphrase_is_grounded_in_exact_local_passage(self):
        self.build()
        result = self.load().search("как обозначить просьбу о спасении", "RU-IVA")
        self.assertEqual(result["search_mode"], "hybrid")
        self.assertEqual(result["answer_status"], "grounded")
        passage, = result["answer"]["passages"]
        citation, = result["items"]
        self.assertEqual(passage["citation_id"], "fieldguide-smoke:morse#sos")
        self.assertEqual(passage["text"], citation["body_markdown"])
        self.assertTrue(citation["source_uri"].startswith("https://www.itu.int/"))

    def test_abstention_and_unknown_ids_do_not_promote_similar_results(self):
        self.build()
        for choices in ([], [999], [True], ["1"]):
            self.model.choices = choices
            result = self.load().search("ремонт принтера", "RU")
            self.assertEqual(result["status"], "insufficient_evidence")
            self.assertNotIn("answer", result)
            self.assertEqual(result["items"], [])

    def test_embedding_mismatch_keeps_only_lexical_search(self):
        self.build()
        self.model.mismatch = True
        result = self.load(chat=None).search("Морзе", "RU")
        self.assertEqual(result["search_mode"], "lexical_fallback")
        self.assertEqual(len(result["items"]), 2)

    def test_without_chat_semantic_candidates_are_separately_labelled(self):
        self.build()
        result = self.load(chat=None).search("как позвать на помощь", "RU")
        self.assertNotIn("answer", result)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["related_items"][0]["citation_id"], "fieldguide-smoke:morse#sos")

    def test_relevant_reference_is_visible_without_chat_answer_but_weak_neighbor_is_not(self):
        doc = json.loads(self.manifest.read_bytes())
        for source in doc["sources"]:
            for section in source["sections"]:
                section["answer_mode"] = "reference_only"
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build()
        guide = self.load()
        result = guide.search("просьба о спасении", "RU")
        self.assertEqual(result["answer_status"], "insufficient_evidence")
        self.assertNotIn("answer", result)
        self.assertEqual([item["citation_id"] for item in result["related_items"]], ["fieldguide-smoke:morse#sos"])
        with patch.object(self.model, "embed", return_value=[normalize([0.2, -1], 2)]):
            weak = guide.search("явнонеподходящийзапрос", "RU")
        self.assertFalse(weak.get("related_items"))
        self.assertFalse(hasattr(self.model, "passages"))

    def test_weak_neighbor_can_be_retrieved_but_not_used_to_generate_an_answer(self):
        doc = json.loads(self.manifest.read_bytes())
        doc["sources"][0]["sections"][1]["answer_mode"] = "reference_only"
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build()
        with patch.object(self.model, "embed", return_value=[normalize([0.2, 1], 2)]):
            candidates = []
            result = self.load().search("несвязаннаяформулировка", "RU", candidate_trace=candidates)
            self.assertIn("fieldguide-smoke:morse#sos", candidates)
            self.assertNotIn("answer", result)
            self.assertFalse(hasattr(self.model, "passages"))
            grounded = self.load().search("сигнал SOS", "RU")
        self.assertEqual(grounded["answer_status"], "grounded")

    def test_concrete_water_use_requires_actual_evidence_even_without_chat(self):
        doc = json.loads(self.manifest.read_bytes())
        source = doc["sources"][0]
        template = source["sections"][0]
        matches = (("dishes", "Мытьё посуды и разделочных досок"),
                   ("toilet", "Вода для сливного бачка унитаза"),
                   ("condensate", "Конденсат из осушителя"))
        source["sections"] = [dict(template, id=identifier, title=title, text=title,
                                   answer_mode="reference_only")
                              for identifier, title in (("brook", "Запас воды из ручья"), *matches)]
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build()
        for chat in (None, "chat:test"):
            for query, topic in (("Вода из ручья для посуды?", "dishes"),
                                 ("Годится ли вода из ручья в унитаз?", "toilet"),
                                 ("Можно ли пить воду из осушителя?", "condensate")):
                result = self.load(chat).search(query, "RU")
                entries = result["items"] + result.get("related_items", [])
                self.assertEqual([item["citation_id"].rsplit("#", 1)[-1] for item in entries], [topic])
                self.assertNotIn("answer", result)

    def test_region_and_reference_only_gate(self):
        doc = json.loads(self.manifest.read_bytes())
        morse, timing = doc["sources"][0]["sections"]
        morse.update(answer_mode="reference_only")
        timing.update(region="RU-MOS")
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.build()
        result = self.load().search("Сигнал SOS", "RU-IVA")
        self.assertEqual(len(result["items"]), 1)
        self.assertNotIn("answer", result)
        self.assertFalse(hasattr(self.model, "passages"))

    def test_release_build_rejects_private_research_extracts(self):
        with self.assertRaisesRegex(ValueError, "explicitly internal corpus"):
            build_library(self.manifest, file_sha256(self.manifest), self.database, "embed:test",
                          MODEL_DIGEST, 2, self.model, research_dirs=(self.database.parent,))
        self.assertFalse(self.database.exists())

    def test_output_and_input_pins_and_existing_generation(self):
        with self.assertRaisesRegex(ValueError, "manifest digest mismatch"):
            self.build(digest="0" * 64)
        self.assertFalse(self.database.exists())
        before = self.build()
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(file_sha256(self.database), before)
        with self.assertRaisesRegex(ValueError, "artifact digest mismatch"):
            LibrarySearch.load(self.database, "0" * 64, self.model, None)

    def test_unapproved_sources_do_not_produce_an_artifact(self):
        doc = json.loads(self.manifest.read_bytes())
        doc["sources"][0]["rights"] = "unknown"
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not approved"):
            self.build()
        self.assertFalse(self.database.exists())

    def test_manifest_gate_rejects_invalid_source_and_section_metadata(self):
        cases = (
            ("root", {"schema": "other"}, "invalid library ID or schema"),
            ("root", {"sources": []}, "library is empty"),
            ("source", {"uri": "https://user:secret@example.test/reference"}, "public HTTPS reference"),
            ("source", {"id": "../unsafe"}, "invalid source ID"),
            ("source", {"sections": []}, "source has no sections"),
            ("section", {"text": "bad\x00text"}, "invalid text field"),
            ("section", {"region": "world-*"}, "invalid section metadata"),
            ("section", {"answer_mode": "unreviewed"}, "invalid section metadata"),
            ("section", {"raw_html": "not part of the contract"}, "expected id page_ref region"),
        )
        for level, update, match in cases:
            with self.subTest(level=level, update=update):
                doc = json.loads(FIXTURE.read_bytes())
                source = doc["sources"][0]
                fields = {"root": doc, "source": source, "section": source["sections"][0]}[level]
                fields.update(update)
                self.manifest.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, match):
                    self.build()
                self.assertFalse(self.database.exists())

    def test_cli_passes_generation_inputs_and_reports_provenance(self):
        manifest_hash = file_sha256(self.manifest)
        argv = ["fieldguide", "--manifest", str(self.manifest), "--manifest-sha256", manifest_hash,
                "--output", str(self.database), "--embedding-model", "embed:test",
                "--embedding-digest", MODEL_DIGEST, "--dimensions", "2", "--ollama-url", "http://127.0.0.1:1234"]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=StringIO) as stdout, \
                patch("fieldguide.library.Ollama", return_value=self.model) as inference:
            main()
        inference.assert_called_once_with("http://127.0.0.1:1234")
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["sha256"], file_sha256(self.database))
        self.assertEqual(receipt["manifest_sha256"], manifest_hash)

    def test_citations_preserve_answer_order_and_are_deduplicated(self):
        self.build()
        self.model.choices = [2, 1, 2]
        # Positive relevance for both source sections; rank the SOS section first.
        with patch.object(self.model, "embed", return_value=[normalize([1, 1], 2)]):
            result = self.load().search("передача точки", "RU", limit=2)
        self.assertEqual([p["citation_id"] for p in result["answer"]["passages"]],
                         ["fieldguide-smoke:morse#timing", "fieldguide-smoke:morse#sos"])
        self.assertEqual({c["citation_id"] for c in result["items"]},
                         {p["citation_id"] for p in result["answer"]["passages"]})

    def test_replacing_a_running_generation_does_not_serve_unpinned_bytes(self):
        self.build()
        library = self.load()
        self.database.rename(self.database.with_suffix(".previous"))
        self.database.write_bytes(self.database.with_suffix(".previous").read_bytes())
        with self.assertRaisesRegex(OSError, "changed after startup"):
            library.search("SOS", "RU")

    def test_invalid_vectors_and_non_loopback_configuration(self):
        for vector in ([float("nan"), 0], [0, 0], [True, 1], [1], [10**500, 1]):
            with self.assertRaises(InferenceError):
                normalize(vector, 2)
        for url in ("https://example.org:11434", "http://localhost:11434", "http://127.0.0.1:11434/api"):
            with self.assertRaises(ValueError):
                Ollama(url)

    def test_openai_compatible_chat_protocol(self):
        inference = Ollama("http://127.0.0.1:11434", "http://127.0.0.1:8100")
        with patch.object(inference.chat_endpoint, "_json", return_value={
            "choices": [{"message": {"content": '{"evidence_ids":[1]}'}}],
        }) as call:
            self.assertEqual(inference.select_evidence("chat:test", "signal", ["A source."]), [1])
        path, request, _ = call.call_args.args
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(request["response_format"]["type"], "json_schema")
        self.assertNotIn("tools", request)
