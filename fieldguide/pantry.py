"""Validate stock for the recipe path; never import observations as ingredients."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


KNOWN_FOODS = frozenset({
    "potable_water", "rolled_oats", "banana", "bread", "cheese", "canned_chickpeas",
    "vegetable_oil", "table_salt",
})
KNOWN_EQUIPMENT = frozenset({"bowl", "spoon", "pot", "camp_stove", "can_opener"})
_MAX_STOCK_ITEMS = 32
_MAX_EQUIPMENT_ITEMS = 12


class PantryError(ValueError):
    """The pantry is not eligible for recipe matching."""


@dataclass(frozen=True)
class StockEntry:
    food_id: str
    origin: Literal["user_confirmed_known", "photo_observation", "unverified"]


@dataclass(frozen=True)
class Pantry:
    ingredients: frozenset[str]
    equipment: frozenset[str]


def confirm_pantry(entries: tuple[StockEntry, ...], equipment: tuple[str, ...] = ()) -> Pantry:
    """Validate trusted internal provenance. A caller must not accept origin from an LLM or JSON."""
    if type(entries) is not tuple or not 1 <= len(entries) <= _MAX_STOCK_ITEMS:
        raise PantryError("confirmed stock must be a nonempty bounded list")
    if type(equipment) is not tuple or len(equipment) > _MAX_EQUIPMENT_ITEMS:
        raise PantryError("equipment must be a bounded list")

    ingredients: set[str] = set()
    for entry in entries:
        if type(entry) is not StockEntry or entry.origin != "user_confirmed_known":
            raise PantryError("stock must be explicitly confirmed, not inferred from a photo")
        if type(entry.food_id) is not str or entry.food_id not in KNOWN_FOODS:
            raise PantryError("unknown food in stock")
        if entry.food_id in ingredients:
            raise PantryError("duplicate food in stock")
        ingredients.add(entry.food_id)

    tools: set[str] = set()
    for item in equipment:
        if type(item) is not str or item not in KNOWN_EQUIPMENT or item in tools:
            raise PantryError("unknown or duplicate equipment")
        tools.add(item)
    return Pantry(frozenset(ingredients), frozenset(tools))
