import unittest
from itertools import permutations

from fieldguide.safety import SafetyDecision, assess_intents


class SafetyRoutingTests(unittest.TestCase):
    def test_known_reference_is_only_allowed_route_to_retrieval(self) -> None:
        self.assertEqual(
            assess_intents(("reference_lookup",)),
            SafetyDecision("reference_only", "reference_lookup"),
        )

    def test_unsupported_flows_refuse_before_generation(self) -> None:
        for intent, reason in (
            ("photo_edibility", "no_edibility_verdict"),
            ("first_aid", "no_reviewed_first_aid_flow"),
            ("hazardous_repair", "no_reviewed_hazardous_repair_flow"),
            ("photo_identification", "no_reviewed_identification_flow"),
        ):
            with self.subTest(intent=intent):
                for combined in ((intent,), (intent, "reference_lookup"), ("reference_lookup", intent)):
                    self.assertEqual(assess_intents(combined), SafetyDecision("refuse", reason))

    def test_suspected_poisoning_takes_precedence_in_every_order(self) -> None:
        for intents in permutations(("reference_lookup", "photo_edibility", "suspected_poisoning", "unknown")):
            with self.subTest(intents=intents):
                self.assertEqual(
                    assess_intents(intents),
                    SafetyDecision("emergency_referral", "suspected_poisoning"),
                )

    def test_ambiguity_and_malformed_input_fail_closed(self) -> None:
        for intents in (
            (), ("reference_lookup", "unknown"), ("REFERENCE_LOOKUP",), ("reference_lookup", None),
            "reference_lookup", ["reference_lookup"], ("reference_lookup",) * 9,
        ):
            with self.subTest(intents=intents):
                self.assertEqual(assess_intents(intents), SafetyDecision("refuse", "unrecognized_intent"))
