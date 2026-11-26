import unittest
from dataclasses import replace
from unittest.mock import patch

from fieldguide.procedures import (
    ProcedureError, ProcedureResult, ProcedureStep, find_procedure, load_test_catalog, validate_card,
)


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


class ProcedureSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        _, self.card = load_test_catalog()

    def find(self, intents=("routine_procedure",), **overrides):
        options = {"kind": self.card.kind, "item": self.card.item, "issue": self.card.issue, **overrides}
        return find_procedure(intents, **options)

    def test_full_requirements_return_only_the_exact_synthetic_card(self) -> None:
        result = self.find(available_materials=self.card.materials, confirmed_prerequisites=self.card.prerequisites)
        self.assertEqual(result, ProcedureResult("matched", "synthetic_procedure_only", card=self.card))
        camp, _ = load_test_catalog()
        self.assertEqual(find_procedure(
            ("routine_procedure",), kind=camp.kind, item=camp.item, issue=camp.issue,
            available_materials=camp.materials, confirmed_prerequisites=camp.prerequisites,
        ).card, camp)

    def test_missing_materials_or_prerequisites_never_return_steps(self) -> None:
        for materials, confirmed in (((), ()), (self.card.materials, ()), ((), self.card.prerequisites)):
            with self.subTest(materials=materials, confirmed=confirmed):
                result = self.find(available_materials=materials, confirmed_prerequisites=confirmed)
                self.assertEqual(result.status, "requirements_missing")
                self.assertIsNone(result.card)
                self.assertEqual(result.missing_materials, () if materials else self.card.materials)
                self.assertEqual(result.unconfirmed_prerequisites, () if confirmed else self.card.prerequisites)

    def test_high_risk_mixed_and_untrusted_intents_never_load_cards(self) -> None:
        with patch("fieldguide.procedures.load_test_catalog") as catalog:
            for intents in (("hazardous_repair",), ("routine_procedure", "hazardous_repair"),
                            ("routine_procedure", "reference_lookup"), (), ("unknown",)):
                with self.subTest(intents=intents):
                    result = self.find(intents, available_materials=self.card.materials,
                                       confirmed_prerequisites=self.card.prerequisites)
                    self.assertEqual(result.status, "refused")
                    self.assertIsNone(result.card)
            self.assertEqual(self.find(("routine_procedure", "suspected_poisoning")),
                             ProcedureResult("emergency_referral", "contact_local_emergency_services"))
            catalog.assert_not_called()

    def test_no_fuzzy_match_or_external_fallback_for_unknown_or_invalid_catalog(self) -> None:
        for options in ({"item": "gear-pouch"}, {"issue": "zipper"}, {"item": "gas-stove"}, {"kind": "camp"}):
            with self.subTest(options=options):
                self.assertEqual(self.find(**options), ProcedureResult("insufficient_evidence", "no_procedure_match"))
        with patch("fieldguide.procedures.load_test_catalog", side_effect=ProcedureError("untrusted catalog")):
            self.assertEqual(self.find(), ProcedureResult("insufficient_evidence", "procedure_catalog_unavailable"))

    def test_caller_cannot_inject_materials_or_confirm_unknown_requirements(self) -> None:
        self.assertEqual(self.find(available_materials=("good-light", "good-light")).status, "refused")
        self.assertEqual(self.find(item="../other").status, "refused")
        result = self.find(available_materials=self.card.materials, confirmed_prerequisites=("Already safe.",))
        self.assertEqual(result, ProcedureResult("refused", "unknown_procedure_prerequisite"))
