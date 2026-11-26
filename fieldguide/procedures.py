"""Structured, internal-only procedure cards for FieldGuide."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


_KEY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_KINDS = ("camp", "gear")


class ProcedureError(ValueError):
    """A procedure card is outside the supported test contract."""


@dataclass(frozen=True)
class ProcedureStep:
    action: str
    check: str


@dataclass(frozen=True)
class ProcedureCard:
    id: str
    revision: int
    kind: Literal["camp", "gear"]
    item: str
    issue: str
    source_uri: str
    materials: tuple[str, ...]
    prerequisites: tuple[str, ...]
    steps: tuple[ProcedureStep, ...]
    result_checks: tuple[str, ...]
    stop_conditions: tuple[str, ...]
    risk: str
    scope: str


def _key(value: str) -> bool:
    return type(value) is str and 1 <= len(value) <= 64 and _KEY.fullmatch(value) is not None


def _text(value: str) -> bool:
    return type(value) is str and 0 < len(value) <= 500 and bool(value.strip()) and value.isprintable()


def _entries(values: tuple[str, ...], predicate: Callable[[str], bool]) -> bool:
    return (
        type(values) is tuple and 1 <= len(values) <= 12
        and all(predicate(item) for item in values) and len(set(values)) == len(values)
    )


def validate_card(card: ProcedureCard) -> None:
    if type(card) is not ProcedureCard or not all(_key(value) for value in (card.id, card.item, card.issue)):
        raise ProcedureError("invalid procedure identity")
    if type(card.revision) is not int or not 1 <= card.revision <= 10_000 or card.kind not in _KINDS:
        raise ProcedureError("invalid procedure revision or kind")
    if card.scope != "test_only" or card.risk != "routine":
        raise ProcedureError("only routine synthetic procedure cards are accepted")
    if card.source_uri != f"urn:fieldguide:test:procedure-{card.id}":
        raise ProcedureError("invalid synthetic procedure source URI")
    if not _entries(card.materials, _key):
        raise ProcedureError("invalid procedure materials")
    for entries in (card.prerequisites, card.result_checks, card.stop_conditions):
        if not _entries(entries, _text):
            raise ProcedureError("procedure requires prerequisites, result checks and stop conditions")
    if type(card.steps) is not tuple or not 1 <= len(card.steps) <= 12:
        raise ProcedureError("procedure requires bounded checked steps")
    for step in card.steps:
        if type(step) is not ProcedureStep or not _text(step.action) or not _text(step.check):
            raise ProcedureError("each procedure step requires an action and check")


_CATALOG = (
    ProcedureCard(
        id="camp-accessory-check", revision=1, kind="camp", item="accessory-bag", issue="missing-items",
        source_uri="urn:fieldguide:test:procedure-camp-accessory-check",
        materials=("inventory-list",),
        prerequisites=("Use a test bag of non-safety-critical items.",),
        steps=(ProcedureStep("Compare the bag contents with the list.", "Record any absent item."),),
        result_checks=("Confirm that the inventory lists all missing items.",),
        stop_conditions=("Stop if the bag contains unfamiliar hazardous objects.",),
        risk="routine", scope="test_only",
    ),
    ProcedureCard(
        id="gear-pouch-check", revision=1, kind="gear", item="storage-pouch", issue="zipper-inspection",
        source_uri="urn:fieldguide:test:procedure-gear-pouch-check",
        materials=("good-light",),
        prerequisites=("The pouch is empty and has no protective or load-bearing role.",),
        steps=(ProcedureStep("Inspect the zipper without forcing it.", "Note any visible obstruction."),),
        result_checks=("Record the observation without claiming a repair.",),
        stop_conditions=("Stop if the zipper binds or the pouch is safety equipment.",),
        risk="routine", scope="test_only",
    ),
)


def load_test_catalog() -> tuple[ProcedureCard, ...]:
    keys: set[tuple[str, str, str]] = set()
    identifiers: set[str] = set()
    for card in _CATALOG:
        validate_card(card)
        key = (card.kind, card.item, card.issue)
        if key in keys or card.id in identifiers:
            raise ProcedureError("duplicate procedure card")
        keys.add(key)
        identifiers.add(card.id)
    return _CATALOG
