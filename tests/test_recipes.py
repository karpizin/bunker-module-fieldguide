import unittest

from fieldguide.pantry import KNOWN_EQUIPMENT, KNOWN_FOODS, PantryError, StockEntry
from fieldguide.recipes import match_recipes


def confirmed(*food_ids):
    return tuple(StockEntry(food_id, "user_confirmed_known") for food_id in food_ids)


class RecipeMatchingTests(unittest.TestCase):
    def test_complete_matches_come_first_and_each_has_test_provenance(self) -> None:
        complete, incomplete = match_recipes(confirmed("bread", "cheese", "banana"))
        self.assertEqual(complete.card.id, "bread-cheese")
        self.assertTrue(complete.requirements_present)
        self.assertEqual(incomplete.card.id, "banana-oats")
        self.assertFalse(incomplete.requirements_present)
        for match in (complete, incomplete):
            self.assertEqual(match.card.scope, "test_only")
            self.assertEqual(match.card.source_uri, f"urn:fieldguide:test:recipe-{match.card.id}")
            self.assertLessEqual(match.card.ingredients, KNOWN_FOODS)
            self.assertLessEqual(match.card.equipment, KNOWN_EQUIPMENT)

    def test_reports_missing_food_and_equipment_separately(self) -> None:
        match, = match_recipes(confirmed("banana", "rolled_oats"), ("spoon",))
        self.assertEqual(match.missing_ingredients, ("potable_water",))
        self.assertEqual(match.missing_equipment, ("bowl",))
        self.assertFalse(match.requirements_present)
        complete, = match_recipes(confirmed("banana", "rolled_oats", "potable_water"), ("spoon", "bowl"))
        self.assertTrue(complete.requirements_present)

    def test_exclusions_apply_even_if_the_ingredient_is_not_in_stock(self) -> None:
        self.assertEqual(match_recipes(confirmed("bread"), excluded_foods=("cheese",)), ())
        self.assertEqual(match_recipes(confirmed("bread", "cheese"), excluded_foods=("cheese",)), ())

    def test_no_match_if_stock_has_only_water_or_unrelated_food(self) -> None:
        self.assertEqual(match_recipes(confirmed("potable_water", "table_salt")), ())

    def test_photo_entry_does_not_get_silently_removed_or_used(self) -> None:
        with self.assertRaises(PantryError):
            match_recipes(confirmed("bread") + (StockEntry("cheese", "photo_observation"),))

    def test_results_are_order_independent_and_limit_is_bounded(self) -> None:
        stock = confirmed("banana", "bread", "potable_water")
        expected = match_recipes(stock, ("spoon",))
        self.assertEqual(match_recipes(tuple(reversed(stock)), ("spoon",)), expected)
        self.assertEqual(match_recipes(stock, ("spoon",), limit=1), expected[:1])
        for options in ({"limit": True}, {"limit": 0}, {"excluded_foods": ("unknown",)}):
            with self.subTest(options=options), self.assertRaises(PantryError):
                match_recipes(stock, **options)
