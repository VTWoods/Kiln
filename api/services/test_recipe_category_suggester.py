from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from api.services.recipe_category_suggester import (
    HybridRecipeCategorySuggester,
    suggest_categories_heuristically,
)


class RecipeCategorySuggesterTests(SimpleTestCase):
    def test_gemini_interactions_lookup_parses_structured_categories(self) -> None:
        fake_client = MagicMock()
        fake_client.interactions.create.return_value = SimpleNamespace(
            output_text=json.dumps({"categories": ["italian", "Main Course", "pasta"]})
        )

        suggester = HybridRecipeCategorySuggester(
            api_key="test-key",
            model="gemini-3.5-flash-lite",
            fallback_model="gemini-4-hydrogen",
            client=fake_client,
        )
        result = suggester.suggest(
            title="Creamy Tuscan Chicken Pasta",
            description="Garlicky chicken pasta.",
            ingredients=["chicken breast", "penne", "parmesan", "spinach"],
            available_categories=["Dinner", "Pasta", "Italian", "Weeknight"],
        )

        self.assertEqual(result.source, "gemini")
        self.assertEqual(result.model_used, "gemini-3.5-flash-lite")
        self.assertEqual(result.categories, ["Dinner", "Pasta", "Italian"])

        fake_client.interactions.create.assert_called_once()
        _, kwargs = fake_client.interactions.create.call_args
        self.assertEqual(kwargs["model"], "gemini-3.5-flash-lite")
        self.assertEqual(kwargs["store"], False)
        self.assertEqual(kwargs["generation_config"], {"thinking_level": "minimal"})
        self.assertEqual(kwargs["response_format"]["mime_type"], "application/json")
        self.assertIn("Weeknight", kwargs["input"])

    def test_falls_back_to_secondary_gemini_model_on_primary_error(self) -> None:
        fake_client = MagicMock()
        fake_client.interactions.create.side_effect = [
            TimeoutError("timed out"),
            SimpleNamespace(
                output_text=json.dumps({"categories": ["Dinner", "Mexican"]})
            ),
        ]

        suggester = HybridRecipeCategorySuggester(
            api_key="test-key",
            model="gemini-3.5-flash-lite",
            fallback_model="gemini-4-hydrogen",
            client=fake_client,
        )
        result = suggester.suggest(
            title="Shrimp Tacos",
            ingredients=["shrimp", "corn tortillas", "lime juice"],
        )

        self.assertEqual(result.source, "gemini")
        self.assertEqual(result.model_used, "gemini-4-hydrogen")
        self.assertEqual(result.categories, ["Dinner", "Mexican"])
        self.assertEqual(fake_client.interactions.create.call_count, 2)

    def test_falls_back_to_local_heuristics_when_gemini_unconfigured_or_fails(self) -> None:
        fake_client = MagicMock()
        fake_client.interactions.create.side_effect = RuntimeError("quota exceeded")

        suggester = HybridRecipeCategorySuggester(
            api_key="test-key",
            model="gemini-3.5-flash-lite",
            client=fake_client,
        )
        result = suggester.suggest(
            title="Beef with Broccoli",
            ingredients=["flank steak", "broccoli", "soy sauce", "shaoxing wine"],
        )
        self.assertEqual(result.source, "heuristic")
        self.assertEqual(result.categories, ["Dinner", "Chinese"])

        no_key = HybridRecipeCategorySuggester(api_key="")
        local_res = no_key.suggest(
            title="Mexican Corn Salad",
            ingredients=["corn", "lime", "cotija cheese"],
        )
        self.assertEqual(local_res.source, "heuristic")
        self.assertEqual(local_res.categories, ["Side Dish", "Salad", "Mexican"])

    def test_heuristic_rules_cover_meal_and_region_pairs(self) -> None:
        self.assertEqual(
            suggest_categories_heuristically(title="Light and Fluffy Buttermilk Pancakes"),
            ["Breakfast"],
        )
        self.assertEqual(
            suggest_categories_heuristically(title="The Best Yorkshire Pudding"),
            ["Side Dish", "Bread & Baking", "British"],
        )
        self.assertEqual(
            suggest_categories_heuristically(
                title="Umma's Soy Sauce",
                ingredients=["soy sauce", "mirin", "garlic"],
            ),
            ["Sauce & Condiment", "Korean"],
        )
