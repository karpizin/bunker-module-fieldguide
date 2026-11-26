import unittest

from fieldguide.pantry import Pantry, PantryError, StockEntry, confirm_pantry


class PantryTests(unittest.TestCase):
    def test_validates_canonical_confirmed_stock_and_equipment(self) -> None:
        self.assertEqual(
            confirm_pantry((
                StockEntry("potable_water", "user_confirmed_known"),
                StockEntry("rolled_oats", "user_confirmed_known"),
            ), ("pot", "spoon")),
            Pantry(frozenset({"potable_water", "rolled_oats"}), frozenset({"pot", "spoon"})),
        )

    def test_recognized_food_from_photo_never_becomes_stock(self) -> None:
        photo = StockEntry("banana", "photo_observation")
        for entries in ((photo,), (StockEntry("bread", "user_confirmed_known"), photo)):
            with self.subTest(entries=entries), self.assertRaisesRegex(PantryError, "not inferred from a photo"):
                confirm_pantry(entries)

    def test_refuses_unverified_arbitrary_or_duplicate_stock(self) -> None:
        bread = StockEntry("bread", "user_confirmed_known")
        for entries in (
            (), (bread,) * 33, (bread, bread),
            (StockEntry("cheese", "unverified"),),
            (StockEntry("wild_mushroom", "user_confirmed_known"),),
            (StockEntry("Bread", "user_confirmed_known"),),
            ({"food_id": "bread", "origin": "user_confirmed_known"},),
        ):
            with self.subTest(entries=entries), self.assertRaises(PantryError):
                confirm_pantry(entries)

    def test_rejects_unsupported_or_duplicate_equipment(self) -> None:
        entries = (StockEntry("bread", "user_confirmed_known"),)
        for equipment in (("unknown",), ("pot", "pot"), ("pot",) * 13, ["pot"]):
            with self.subTest(equipment=equipment), self.assertRaises(PantryError):
                confirm_pantry(entries, equipment)
