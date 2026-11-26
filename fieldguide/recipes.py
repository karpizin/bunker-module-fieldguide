"""Deterministic matching for a small, internal-only recipe card catalog."""

from __future__ import annotations

from dataclasses import dataclass

from .pantry import KNOWN_FOODS, PantryError, StockEntry, confirm_pantry


@dataclass(frozen=True)
class RecipeCard:
    id: str
    source_uri: str
    ingredients: frozenset[str]
    equipment: frozenset[str]
    scope: str = "test_only"


@dataclass(frozen=True)
class RecipeMatch:
    card: RecipeCard
    missing_ingredients: tuple[str, ...]
    missing_equipment: tuple[str, ...]

    @property
    def requirements_present(self) -> bool:
        return not (self.missing_ingredients or self.missing_equipment)


# Original synthetic cards exercise requirements only; they are not cooking instructions.
_CARDS = (
    RecipeCard(
        "banana-oats", "urn:fieldguide:test:recipe-banana-oats",
        frozenset({"banana", "rolled_oats", "potable_water"}), frozenset({"bowl", "spoon"}),
    ),
    RecipeCard(
        "bread-cheese", "urn:fieldguide:test:recipe-bread-cheese",
        frozenset({"bread", "cheese"}), frozenset(),
    ),
    RecipeCard(
        "chickpea-oil", "urn:fieldguide:test:recipe-chickpea-oil",
        frozenset({"canned_chickpeas", "vegetable_oil"}), frozenset({"bowl", "spoon", "can_opener"}),
    ),
)


def match_recipes(
    entries: tuple[StockEntry, ...], equipment: tuple[str, ...] = (),
    *, excluded_foods: tuple[str, ...] = (), limit: int = 5,
) -> tuple[RecipeMatch, ...]:
    """Match confirmed inventory; presence does not establish quantity or food safety."""
    pantry = confirm_pantry(entries, equipment)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise PantryError("recipe match limit must be between 1 and 10")
    if type(excluded_foods) is not tuple or len(excluded_foods) > len(KNOWN_FOODS):
        raise PantryError("excluded foods must be a bounded list")
    excluded = set()
    for item in excluded_foods:
        if type(item) is not str or item not in KNOWN_FOODS or item in excluded:
            raise PantryError("unknown or duplicate excluded food")
        excluded.add(item)

    matches = []
    for card in _CARDS:
        matched_food = (card.ingredients & pantry.ingredients) - {"potable_water"}
        if card.ingredients & excluded or not matched_food:
            continue
        matches.append(RecipeMatch(
            card,
            tuple(sorted(card.ingredients - pantry.ingredients)),
            tuple(sorted(card.equipment - pantry.equipment)),
        ))
    matches.sort(key=lambda match: (
        len(match.missing_ingredients) + len(match.missing_equipment), match.card.id,
    ))
    return tuple(matches[:limit])
