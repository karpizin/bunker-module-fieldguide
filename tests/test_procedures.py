import unittest
from dataclasses import replace
from unittest.mock import patch

from fieldguide.procedures import ProcedureError, ProcedureStep, load_test_catalog, validate_card


class ProcedureCardTests(unittest.TestCase):
    def test_catalog_cards_document_all_required_safety_fields(self) -> None:
        cards = load_test_catalog()
        self.assertEqual({card.kind for card in cards}, {"camp", "gear"})
        for card in cards:
            with self.subTest(card=card.id):
                validate_card(card)
                self.assertEqual(card.scope, "test_only")
                self.assertEqual(card.risk, "routine")
                self.assertEqual(card.source_uri, f"urn:fieldguide:test:procedure-{card.id}")
                self.assertTrue(card.materials and card.prerequisites and card.result_checks and card.stop_conditions)
                self.assertTrue(all(step.action and step.check for step in card.steps))

    def test_missing_checks_materials_or_stop_conditions_fail_validation(self) -> None:
        card, _ = load_test_catalog()
        for changes in (
            {"materials": ()}, {"materials": ("same", "same")}, {"prerequisites": ()},
            {"steps": ()}, {"steps": (ProcedureStep("Do something", ""),)}, {"result_checks": ()},
            {"stop_conditions": (" ",)}, {"stop_conditions": ("x" * 501,)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ProcedureError):
                validate_card(replace(card, **changes))

    def test_external_hazardous_or_unattributed_cards_are_rejected(self) -> None:
        card, _ = load_test_catalog()
        for changes in (
            {"risk": "hazardous"}, {"risk": "unknown"}, {"scope": "production"},
            {"source_uri": "https://example.invalid/manual.pdf"}, {"source_uri": ""},
            {"scope": ""}, {"revision": True}, {"kind": "gas"}, {"issue": "../unsafe"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ProcedureError):
                validate_card(replace(card, **changes))

    def test_catalog_rejects_duplicate_selectors_and_ids(self) -> None:
        card, _ = load_test_catalog()
        for other in (
            replace(card, id="duplicate-selector", source_uri="urn:fieldguide:test:procedure-duplicate-selector"),
            replace(card, issue="different-issue"),
        ):
            with self.subTest(other=other), patch("fieldguide.procedures._CATALOG", (card, other)):
                with self.assertRaisesRegex(ProcedureError, "duplicate"):
                    load_test_catalog()
