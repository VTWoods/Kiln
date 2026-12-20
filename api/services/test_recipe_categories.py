from __future__ import annotations

from django.test import SimpleTestCase

from api.services.recipe_categories import (
    DEFAULT_MEAL_CATEGORIES,
    DEFAULT_REGION_CATEGORIES,
    normalize_categories,
    normalize_category_name,
    sort_category_names,
    suggest_categories_from_metadata,
)


class RecipeCategoriesServiceTests(SimpleTestCase):
    def test_normalize_category_name_canonicalizes_defaults_and_aliases(self) -> None:
        self.assertEqual(normalize_category_name("  dinner  "), "Dinner")
        self.assertEqual(normalize_category_name("mexican"), "Mexican")
        self.assertEqual(normalize_category_name("ITALIAN"), "Italian")
        self.assertEqual(normalize_category_name("  Holiday   Favorites "), "Holiday Favorites")
        self.assertEqual(normalize_category_name("   "), "")

        # Aliases only apply when explicitly enabled (e.g. scraper/AI metadata)
        self.assertEqual(normalize_category_name("Main Course"), "Main Course")
        self.assertEqual(
            normalize_category_name("Main Course", apply_aliases=True), "Dinner"
        )
        self.assertEqual(
            normalize_category_name("Tex-Mex", apply_aliases=True), "Mexican"
        )
        self.assertEqual(
            normalize_category_name("Sides", apply_aliases=True), "Side Dish"
        )

    def test_normalize_and_sort_categories_dedupes_and_orders_defaults_first(self) -> None:
        result = normalize_categories(
            ["Weeknight", "italian", "Dinner", "ITALIAN", "Grilling", "pasta", ""]
        )
        self.assertEqual(result, ["Dinner", "Pasta", "Italian", "Grilling", "Weeknight"])

        self.assertEqual(
            sort_category_names(["Mexican", "Breakfast", "Zesty"]),
            ["Breakfast", "Mexican", "Zesty"],
        )

    def test_suggest_categories_from_metadata_filters_to_curated_values(self) -> None:
        suggested = suggest_categories_from_metadata(
            raw_category="Main Course, Pasta, 5-Star Favorites",
            raw_cuisine="Italian-American",
        )
        self.assertEqual(suggested, ["Dinner", "Pasta", "Italian"])

        korean = suggest_categories_from_metadata(
            raw_category="Sauces",
            raw_cuisine="Korean",
        )
        self.assertEqual(korean, ["Sauce & Condiment", "Korean"])

        self.assertIn("Dinner", DEFAULT_MEAL_CATEGORIES)
        self.assertIn("Italian", DEFAULT_REGION_CATEGORIES)
        self.assertIn("Mexican", DEFAULT_REGION_CATEGORIES)
