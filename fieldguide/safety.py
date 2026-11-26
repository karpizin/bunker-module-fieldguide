"""Pre-generation routing for structured FieldGuide intents."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class SafetyDecision:
    route: Literal["reference_only", "refuse", "emergency_referral"]
    reason: str


_REFUSALS = (
    ("photo_edibility", "no_edibility_verdict"),
    ("first_aid", "no_reviewed_first_aid_flow"),
    ("hazardous_repair", "no_reviewed_hazardous_repair_flow"),
    ("photo_identification", "no_reviewed_identification_flow"),
)
_KNOWN_INTENTS = frozenset(intent for intent, _ in _REFUSALS) | {
    "reference_lookup", "suspected_poisoning",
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
    return SafetyDecision("reference_only", "reference_lookup")
