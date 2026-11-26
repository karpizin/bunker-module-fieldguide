import tempfile
import unittest
from dataclasses import asdict, replace
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from fieldguide.ingest import build_index
from fieldguide.safety import SafeResponse, SafetyDecision, assess_intents, respond
from fieldguide.search import SearchError, SearchResult, search_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class SafetyRoutingTests(unittest.TestCase):
    def test_routine_procedures_use_a_separate_route_only_when_unambiguous(self) -> None:
        self.assertEqual(assess_intents(("routine_procedure",)).route, "routine_procedure")
        self.assertEqual(assess_intents(("reference_lookup", "routine_procedure")).route, "refuse")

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


class SafetyResponseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.store = PackStore(root / "store")
        self.store.install_and_activate(FIXTURE)
        self.index = root / "pages.jsonl"
        _, self.digest = build_index(self.store, "synthetic-pack", self.index)

    def respond(self, *intents, query="стабильность"):
        return respond(
            intents, store=self.store, pack_id="synthetic-pack", index=self.index,
            expected_sha256=self.digest, query=query, region="ZZ-TEST",
        )

    def test_high_risk_and_emergency_never_invoke_retrieval(self) -> None:
        with patch("fieldguide.safety.search_index") as search:
            for intent, code in (
                ("photo_edibility", "no_edibility_verdict"),
                ("first_aid", "no_reviewed_first_aid_flow"),
                ("hazardous_repair", "no_reviewed_hazardous_repair_flow"),
            ):
                with self.subTest(intent=intent):
                    result = self.respond("reference_lookup", intent)
                    self.assertEqual(result, SafeResponse("refused", code))
            self.assertEqual(
                self.respond("reference_lookup", "suspected_poisoning"),
                SafeResponse("emergency_referral", "contact_local_emergency_services"),
            )
            search.assert_not_called()

    def test_real_reference_response_contains_only_stable_identifiers(self) -> None:
        self.assertEqual(asdict(self.respond("reference_lookup")), {
            "status": "reference",
            "code": "citations_only",
            "citation_ids": ("synthetic-pack@0.1.0:content/synthetic-card.md#p2",),
        })
        self.assertEqual(
            self.respond("reference_lookup", query="unknownword"),
            SafeResponse("insufficient_evidence", "no_reference_match"),
        )

    def test_candidate_text_and_metadata_are_not_forwarded(self) -> None:
        result = search_index(
            self.store, "synthetic-pack", self.index, self.digest, "стабильность",
            region="ZZ-TEST", risk="reference",
        )
        citation, = result.citations
        tagged = replace(citation, text="UNREVIEWED_TEXT", source_title="UNREVIEWED_TITLE",
                         source_uri="UNREVIEWED_URI", page_label="UNREVIEWED_LABEL")
        with patch("fieldguide.safety.search_index", return_value=SearchResult("matches", (tagged,))):
            self.assertEqual(
                self.respond("reference_lookup"),
                SafeResponse("reference", "citations_only", (citation.citation_id,)),
            )
        for bad in (
            "unstructured candidate",
            SearchResult("matches", (replace(citation, citation_id=citation.citation_id + "\nunsafe"),)),
            SearchResult("matches", (citation, citation)),
            SearchResult("insufficient_evidence", (citation,)),
        ):
            with self.subTest(candidate=bad), patch("fieldguide.safety.search_index", return_value=bad):
                self.assertEqual(
                    self.respond("reference_lookup"),
                    SafeResponse("insufficient_evidence", "invalid_reference_result"),
                )

    def test_search_error_detail_is_not_forwarded(self) -> None:
        with patch("fieldguide.safety.search_index", side_effect=SearchError("internal path or text")):
            self.assertEqual(
                self.respond("reference_lookup"),
                SafeResponse("insufficient_evidence", "reference_index_unavailable"),
            )

    def test_routine_procedure_does_not_fall_through_to_reference_search(self) -> None:
        with patch("fieldguide.safety.search_index") as search:
            self.assertEqual(self.respond("routine_procedure").status, "refused")
            search.assert_not_called()
