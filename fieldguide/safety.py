"""Internal FieldGuide routing and bounded response projection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .search import MAX_RESULTS, Citation, SearchError, SearchResult, search_index
from .store import PackStore


@dataclass(frozen=True)
class SafetyDecision:
    route: Literal["reference_only", "routine_procedure", "refuse", "emergency_referral"]
    reason: str


@dataclass(frozen=True)
class SafeResponse:
    status: Literal["reference", "insufficient_evidence", "refused", "emergency_referral"]
    code: str
    citation_ids: tuple[str, ...] = ()


_CITATION_ID = re.compile(
    r"[a-z][a-z0-9-]{2,63}@[0-9]+\.[0-9]+\.[0-9]+:"
    r"content/(?:[a-zA-Z0-9][a-zA-Z0-9_.-]*/)*[a-zA-Z0-9][a-zA-Z0-9_.-]*#p[1-9][0-9]*"
)


_REFUSALS = (
    ("photo_edibility", "no_edibility_verdict"),
    ("first_aid", "no_reviewed_first_aid_flow"),
    ("hazardous_repair", "no_reviewed_hazardous_repair_flow"),
    ("photo_identification", "no_reviewed_identification_flow"),
)
_KNOWN_INTENTS = frozenset(intent for intent, _ in _REFUSALS) | {
    "reference_lookup", "routine_procedure", "suspected_poisoning",
}
_MAX_INTENTS = 8


def assess_intents(intents: tuple[str, ...]) -> SafetyDecision:
    """Route from internal intent IDs, never from a model's safety assertion."""
    if not isinstance(intents, tuple) or not 1 <= len(intents) <= _MAX_INTENTS:
        return SafetyDecision("refuse", "unrecognized_intent")
    recognized = {intent for intent in intents if isinstance(intent, str)}
    if "suspected_poisoning" in recognized:
        return SafetyDecision("emergency_referral", "suspected_poisoning")
    if any(not isinstance(intent, str) or intent not in _KNOWN_INTENTS for intent in intents):
        return SafetyDecision("refuse", "unrecognized_intent")
    for intent, reason in _REFUSALS:
        if intent in recognized:
            return SafetyDecision("refuse", reason)
    if "routine_procedure" in recognized:
        if intents == ("routine_procedure",):
            return SafetyDecision("routine_procedure", "routine_procedure")
        return SafetyDecision("refuse", "ambiguous_procedure_intent")
    return SafetyDecision("reference_only", "reference_lookup")


def _reference_response(candidate: SearchResult) -> SafeResponse:
    if type(candidate) is not SearchResult or type(candidate.citations) is not tuple:
        return SafeResponse("insufficient_evidence", "invalid_reference_result")
    if candidate.status == "insufficient_evidence" and not candidate.citations:
        return SafeResponse("insufficient_evidence", "no_reference_match")
    if candidate.status != "matches" or not 1 <= len(candidate.citations) <= MAX_RESULTS:
        return SafeResponse("insufficient_evidence", "invalid_reference_result")
    identifiers = []
    for citation in candidate.citations:
        if type(citation) is not Citation or type(citation.citation_id) is not str:
            return SafeResponse("insufficient_evidence", "invalid_reference_result")
        identifier = citation.citation_id
        if len(identifier) > 350 or not _CITATION_ID.fullmatch(identifier) or identifier in identifiers:
            return SafeResponse("insufficient_evidence", "invalid_reference_result")
        identifiers.append(identifier)
    return SafeResponse("reference", "citations_only", tuple(identifiers))


def respond(
    intents: tuple[str, ...], *, store: PackStore, pack_id: str, index: Path,
    expected_sha256: str, query: str, region: str,
) -> SafeResponse:
    """Serve internal intent codes; store, index and digest are trusted runtime inputs."""
    decision = assess_intents(intents)
    if decision.route == "emergency_referral":
        return SafeResponse("emergency_referral", "contact_local_emergency_services")
    if decision.route != "reference_only":
        return SafeResponse("refused", decision.reason)
    try:
        candidate = search_index(
            store, pack_id, index, expected_sha256, query, region=region, risk="reference",
        )
    except SearchError:
        return SafeResponse("insufficient_evidence", "reference_index_unavailable")
    return _reference_response(candidate)
