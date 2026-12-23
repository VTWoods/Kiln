"""Tests for Kiln's embedded MCP tools and StreamableHTTP ASGI integration."""

from __future__ import annotations

import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.asgi import get_asgi_application
from django.test import TestCase, TransactionTestCase, override_settings
from starlette.testclient import TestClient

from api.models import (
    IngredientAisleOverride,
    MealPlanEntry,
    PantryStaple,
    Recipe,
    RecipeIngredient,
    ShoppingList,
    ShoppingListItem,
)
from api.services.caster import CastDevice
from api.services.importer import ImportedIngredient, ImportedRecipe
from api.services.mcp_auth import CloudflareAccessVerifier
from api.services.mcp_server import (
    _add_items_to_shopping_list_sync,
    _add_meal_plan_entry_sync,
    _add_meal_plan_to_shopping_list_sync,
    _add_recipe_to_shopping_list_sync,
    _cast_recipe_sync,
    _clear_checked_items_sync,
    _create_recipe_sync,
    _create_shopping_list_sync,
    _get_meal_plan_ingredients_sync,
    _get_meal_plan_sync,
    _get_recipe_sync,
    _get_shopping_list_sync,
    _import_recipe_from_url_sync,
    _list_cast_devices_sync,
    _list_pantry_staples_sync,
    _list_recipe_categories_sync,
    _list_shopping_lists_sync,
    _remove_meal_plan_entry_sync,
    _search_recipes_sync,
    _update_recipe_sync,
    _update_shopping_list_item_sync,
    build_mcp_http_app,
)
from kiln_project.asgi import build_root_asgi_app


class _FakeImporter:
    def import_url(self, url: str) -> ImportedRecipe:
        return ImportedRecipe(
            title="Lemon Garlic Salmon",
            description="Quick weeknight baked salmon.",
            instructions="Season salmon.\n\nBake at 400F for 15 minutes.",
            servings=4,
            prep_minutes=10,
            cook_minutes=15,
            source_url=url,
            image_url="",
            candidate_images=[],
            ingredients=[
                ImportedIngredient(
                    raw="1.5 lb salmon fillets",
                    name="salmon fillets",
                    quantity="1.5",
                    unit="lb",
                ),
                ImportedIngredient(
                    raw="3 cloves garlic, minced",
                    name="garlic",
                    quantity="3",
                    unit="clove",
                    preparation="minced",
                ),
                ImportedIngredient(
                    raw="1 tsp salt",
                    name="salt",
                    quantity="1",
                    unit="tsp",
                ),
            ],
            categories=["Dinner"],
        )


class _FakeCategorySuggester:
    def suggest(self, **kwargs):
        return SimpleNamespace(
            categories=["Dinner", "American"],
            source="heuristic",
            model_used="",
        )


class _FakeCaster:
    def __init__(self) -> None:
        self.cast_calls: list[tuple[str, int, str]] = []

    def discover(self, timeout: float = 3.0) -> list[CastDevice]:
        return [
            CastDevice(
                name="Kitchen Display",
                model="Google Nest Hub",
                host="192.0.2.50",
                port=8009,
                uuid="uuid-kitchen",
            )
        ]

    def cast_url(self, host: str, port: int, page_url: str) -> str:
        self.cast_calls.append((host, port, page_url))
        return page_url

    def stop(self, host: str, port: int) -> None:
        pass


class MCPToolDomainTests(TestCase):
    def setUp(self) -> None:
        self.recipe = Recipe.objects.create(
            title="Chicken Spinach Pasta",
            description="Creamy skillet pasta",
            instructions="Boil pasta.\n\nSaute chicken and spinach.",
            servings=4,
            prep_minutes=10,
            cook_minutes=20,
        )
        RecipeIngredient.objects.create(
            recipe=self.recipe,
            name="chicken breast",
            quantity="1",
            unit="lb",
            sort_order=0,
        )
        RecipeIngredient.objects.create(
            recipe=self.recipe,
            name="baby spinach",
            quantity="3",
            unit="cup",
            sort_order=1,
        )
        RecipeIngredient.objects.create(
            recipe=self.recipe,
            name="salt",
            quantity="1",
            unit="tsp",
            sort_order=2,
        )
        PantryStaple.objects.get_or_create(
            ingredient_key="salt", defaults={"name": "salt"}
        )

    def test_search_and_get_recipe(self) -> None:
        res = _search_recipes_sync(query="spinach chicken")
        self.assertEqual(res["total_matching"], 1)
        self.assertEqual(res["recipes"][0]["id"], self.recipe.id)

        detail = _get_recipe_sync(self.recipe.id)
        self.assertEqual(detail["title"], "Chicken Spinach Pasta")
        self.assertEqual(len(detail["ingredients"]), 3)
        by_name = {i["name"]: i for i in detail["ingredients"]}
        self.assertTrue(by_name["salt"]["is_pantry_staple"])
        self.assertFalse(by_name["baby spinach"]["is_pantry_staple"])

    def test_create_update_and_list_categories(self) -> None:
        created = _create_recipe_sync(
            title="Veggie Tacos",
            ingredients=["2 cups black beans", "1 large avocado, diced"],
            instructions="Warm tortillas and fill.",
            servings=4,
            categories=["Dinner", "Mexican"],
        )
        self.assertEqual(created["title"], "Veggie Tacos")
        self.assertEqual(len(created["ingredients"]), 2)
        self.assertIn("Mexican", created["categories"])

        updated = _update_recipe_sync(
            created["id"],
            servings=6,
            categories=["Lunch", "Mexican"],
        )
        self.assertEqual(updated["servings"], 6)
        self.assertEqual(updated["title"], "Veggie Tacos")
        self.assertEqual(len(updated["ingredients"]), 2)
        self.assertIn("Lunch", updated["categories"])

        cats = _list_recipe_categories_sync()
        self.assertIn("Dinner", cats["categories"])
        self.assertIn("Mexican", cats["categories"])

    def test_import_recipe_from_url(self) -> None:
        with (
            patch("api.services.mcp_server.get_importer", return_value=_FakeImporter()),
            patch(
                "api.services.mcp_server.get_category_suggester",
                return_value=_FakeCategorySuggester(),
            ),
        ):
            imported = _import_recipe_from_url_sync("https://example.com/salmon")
        self.assertEqual(imported["title"], "Lemon Garlic Salmon")
        self.assertEqual(len(imported["ingredients"]), 3)
        self.assertIn("Dinner", imported["categories"])

    def test_meal_plan_and_shopping_list_workflow(self) -> None:
        entry = _add_meal_plan_entry_sync("2026-12-23", self.recipe.id, notes="Weeknight")
        self.assertEqual(entry["recipe_id"], self.recipe.id)

        plan = _get_meal_plan_sync("2026-12-23")
        self.assertEqual(plan["week_start"], "2026-12-21")
        self.assertEqual(plan["week_end"], "2026-12-27")
        self.assertEqual(len(plan["entries"]), 1)

        mp_ings = _get_meal_plan_ingredients_sync("2026-12-21")
        self.assertEqual(len(mp_ings["ingredients"]), 3)

        created_list = _create_shopping_list_sync("Weekly Groceries", ["1 gallon milk"])
        list_id = created_list["id"]
        self.assertEqual(created_list["item_count"], 1)

        after_mp = _add_meal_plan_to_shopping_list_sync(
            list_id, week_start="2026-12-21", include_pantry_staples=False
        )
        self.assertEqual(after_mp["added_ingredient_count"], 2)
        self.assertIn("salt", after_mp["skipped_pantry_staples"])
        self.assertIn("Produce", after_mp["items_by_aisle"])

        added_more = _add_items_to_shopping_list_sync(list_id, ["2 lbs chicken breast"])
        chicken = [i for i in added_more["items"] if "chicken" in i["name"].lower()][0]
        self.assertEqual(chicken["quantity"], "3")
        self.assertEqual(chicken["unit"], "pound")

        updated_item = _update_shopping_list_item_sync(
            list_id, chicken["id"], checked=True, aisle="Meat & Seafood"
        )
        self.assertTrue(updated_item["checked"])
        self.assertEqual(updated_item["aisle"], "Meat & Seafood")
        self.assertTrue(
            IngredientAisleOverride.objects.filter(
                ingredient_key="chicken breast", aisle="Meat & Seafood"
            ).exists()
        )

        cleared = _clear_checked_items_sync(list_id)
        self.assertEqual(cleared["cleared_count"], 1)
        self.assertEqual(cleared["checked_count"], 0)

        lists = _list_shopping_lists_sync()
        self.assertEqual(len(lists["shopping_lists"]), 1)
        fetched = _get_shopping_list_sync(list_id)
        self.assertEqual(fetched["id"], list_id)

        removed = _remove_meal_plan_entry_sync(entry["id"])
        self.assertTrue(removed["removed"])
        self.assertFalse(MealPlanEntry.objects.filter(pk=entry["id"]).exists())

    def test_add_recipe_to_shopping_list_and_pantry_staples(self) -> None:
        sl = ShoppingList.objects.create(name="Quick Run")
        res = _add_recipe_to_shopping_list_sync(sl.id, self.recipe.id)
        self.assertEqual(res["added_ingredient_count"], 2)
        self.assertEqual(res["skipped_pantry_staples"], ["salt"])

        staples = _list_pantry_staples_sync()
        names = [s["name"] for s in staples["pantry_staples"]]
        self.assertIn("salt", names)

    @override_settings(PUBLIC_BASE_URL="https://kiln.example.com")
    def test_cast_discovery_and_cast_by_name(self) -> None:
        fake_caster = _FakeCaster()
        with patch("api.services.mcp_server.get_caster", return_value=fake_caster):
            devices = _list_cast_devices_sync()
            self.assertEqual(len(devices["devices"]), 1)
            self.assertEqual(devices["devices"][0]["name"], "Kitchen Display")

            cast_res = _cast_recipe_sync(self.recipe.id, "kitchen")
            self.assertEqual(cast_res["status"], "ok")
            self.assertEqual(cast_res["host"], "192.0.2.50")
            self.assertEqual(
                cast_res["url"],
                f"https://kiln.example.com/api/cast/recipes/{self.recipe.id}/view",
            )


class MCPStreamableHTTPASGITests(TransactionTestCase):
    def setUp(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        self.verifier = CloudflareAccessVerifier(
            team_domain="example-team.cloudflareaccess.com",
            audience="kiln-mcp-aud",
            jwks_client=SimpleNamespace(
                get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=self.public_key)
            ),
        )
        self.recipe = Recipe.objects.create(
            title="Tomato Soup",
            description="Cozy soup",
            instructions="Simmer tomatoes.",
            servings=2,
        )
        RecipeIngredient.objects.create(
            recipe=self.recipe,
            name="crushed tomatoes",
            quantity="28",
            unit="oz",
            sort_order=0,
        )

    def _mint_cf_jwt(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "aud": ["kiln-mcp-aud"],
                "iss": "https://example-team.cloudflareaccess.com",
                "email": "cook@example.com",
                "exp": now + 300,
            },
            self.private_key,
            algorithm="RS256",
        )

    def test_asgi_router_enforces_cf_jwt_and_serves_mcp_and_django(self) -> None:
        mcp_app = build_mcp_http_app(
            allowed_hosts=["kiln-mcp.example.com"],
            cf_verifier=self.verifier,
        )
        root_app = build_root_asgi_app(get_asgi_application(), mcp_app)

        mcp_headers = {
            "Host": "kiln-mcp.example.com",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

        with TestClient(root_app) as client:
            # Django health endpoint still works untouched
            health = client.get("/api/health", headers={"Host": "kiln.example.com"})
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["status"], "ok")

            # Unauthenticated /mcp is rejected with 401
            unauth = client.post(
                "/mcp",
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                },
            )
            self.assertEqual(unauth.status_code, 401)

            # Authenticated initialize works (including trailing slash /mcp/)
            auth_headers = {
                **mcp_headers,
                "Cf-Access-Jwt-Assertion": self._mint_cf_jwt(),
            }
            init_resp = client.post(
                "/mcp/",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                },
            )
            self.assertEqual(init_resp.status_code, 200)
            init_data = init_resp.json()
            self.assertEqual(init_data["result"]["serverInfo"]["name"], "Kiln")

            # tools/list returns all 21 tools and omits destructive delete tools
            list_resp = client.post(
                "/mcp",
                headers=auth_headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            self.assertEqual(list_resp.status_code, 200)
            tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
            self.assertEqual(len(tool_names), 21)
            self.assertIn("search_recipes", tool_names)
            self.assertIn("add_meal_plan_to_shopping_list", tool_names)
            self.assertIn("cast_recipe", tool_names)
            self.assertNotIn("delete_recipe", tool_names)
            self.assertNotIn("delete_shopping_list", tool_names)

            # tools/call invokes search_recipes end-to-end
            call_resp = client.post(
                "/mcp",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "search_recipes",
                        "arguments": {"query": "tomato"},
                    },
                },
            )
            self.assertEqual(call_resp.status_code, 200)
            result = call_resp.json()["result"]
            self.assertFalse(result.get("isError"))
            self.assertIn("Tomato Soup", str(result))

            # Disallowed Host header is rejected by DNS rebinding protection (421)
            bad_host = client.post(
                "/mcp",
                headers={**auth_headers, "Host": "evil.example.org"},
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            )
            self.assertEqual(bad_host.status_code, 421)
