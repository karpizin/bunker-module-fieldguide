"""Check the standalone bank and conversation fixture against the test contract."""

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class FunctionalQuestionBankTests(unittest.TestCase):
    def test_standalone_and_dialogue_contract(self):
        bank = (ROOT / "docs/FIELD_FUNCTIONAL_1000.md").read_text(encoding="utf-8")
        topics = re.split(r"^## ", bank, flags=re.MULTILINE)[1:]
        self.assertEqual(len(topics), 24)
        self.assertEqual(len({topic.splitlines()[0] for topic in topics}), 24)
        queries = []
        for topic in topics:
            with self.subTest(topic=topic.splitlines()[0]):
                prompts = re.findall(r"^(\d+)\. (.+\?)$", topic, re.MULTILINE)
                self.assertEqual([int(number) for number, _ in prompts], list(range(1, 41)))
                queries.extend(query for _, query in prompts)

        fixture = json.loads(
            (ROOT / "fixtures/field-functional-dialogues-1000.json").read_text(encoding="utf-8")
        )
        self.assertEqual((fixture["schema_version"], fixture["locale"]), (1, "ru"))
        self.assertEqual(len(fixture["cases"]), 10)
        for index, case in enumerate(fixture["cases"], 1):
            expected_id = f"D{index:02d}"
            self.assertEqual(case["id"], expected_id)
            self.assertTrue(case["title"].strip())
            self.assertEqual(len(case["turns"]), 4)
            for offset, turn in enumerate(case["turns"], 1):
                self.assertEqual(turn["id"], f"{expected_id}.{offset}")
                self.assertTrue(turn["expectation"].strip())
                queries.append(turn["query"])
        self.assertEqual(len(queries), 1000)

        canonical = set()
        for query in queries:
            with self.subTest(query=query):
                self.assertTrue(query.endswith("?"))
                self.assertLessEqual(len(query), 256)
                self.assertRegex(query, "[А-Яа-яЁё]")
                key = " ".join(re.findall(r"[^\W_]+", query.casefold().replace("ё", "е")))
                self.assertNotIn(key, canonical)
                canonical.add(key)
