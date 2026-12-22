from __future__ import annotations

import json

from django.test import Client, TestCase

from api.models import Recipe


class ShoppingListsViewTests(TestCase):
    def setUp(self) -> None:
        self.client = Client()

    def test_shopping_list_crud_validation_and_item_operations(self) -> None:
        # Reject blank name
        bad_list = self.client.post(
            "/api/shopping-lists",
            data=json.dumps({"name": "  "}),
            content_type="application/json",
        )
        self.assertEqual(bad_list.status_code, 400)

        recipe = Recipe.objects.create(title="Tacos")

        # Create list
        l_res = self.client.post(
            "/api/shopping-lists",
            data=json.dumps({"name": "11/21/2026"}),
            content_type="application/json",
        )
        self.assertEqual(l_res.status_code, 201)
        list_id = l_res.json()["id"]

        # Reject empty items batch
        bad_items = self.client.post(
            f"/api/shopping-lists/{list_id}/items",
            data=json.dumps({"items": [{"name": "  "}]}),
            content_type="application/json",
        )
        self.assertEqual(bad_items.status_code, 400)

        # Add items (one linked to recipe, one manual)
        add_res = self.client.post(
            f"/api/shopping-lists/{list_id}/items",
            data=json.dumps(
                {
                    "items": [
                        {"quantity": "1", "unit": "lb", "name": "beef", "recipe_id": recipe.id},
                        {"quantity": "", "unit": "", "name": "paper towels"},
                    ]
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(add_res.status_code, 201)
        items = add_res.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["recipe_title"], "Tacos")
        self.assertEqual(items[0]["recipes"], [{"id": recipe.id, "title": "Tacos"}])
        self.assertEqual(items[0]["aisle"], "Meat & Seafood")
        self.assertEqual(items[1]["aisle"], "Household & Paper")
        self.assertIn("Produce", add_res.json()["aisles"])
        self.assertIn("Crafts & Office", add_res.json()["aisles"])

        # Reject invalid aisle PATCH
        bad_aisle = self.client.patch(
            f"/api/shopping-lists/{list_id}/items/{items[1]['id']}",
            data=json.dumps({"aisle": "Invalid Aisle"}),
            content_type="application/json",
        )
        self.assertEqual(bad_aisle.status_code, 400)

        # Updating an item's aisle persists an override remembered for future additions
        aisle_patch = self.client.patch(
            f"/api/shopping-lists/{list_id}/items/{items[1]['id']}",
            data=json.dumps({"aisle": "Pantry & Baking"}),
            content_type="application/json",
        )
        self.assertEqual(aisle_patch.status_code, 200)
        self.assertEqual(aisle_patch.json()["aisle"], "Pantry & Baking")

        # Verify override applies on a new list for the same item
        l2_id = self.client.post(
            "/api/shopping-lists",
            data=json.dumps({"name": "Next Week"}),
            content_type="application/json",
        ).json()["id"]
        l2_res = self.client.post(
            f"/api/shopping-lists/{l2_id}/items",
            data=json.dumps({"items": [{"name": "paper towels"}]}),
            content_type="application/json",
        )
        self.assertEqual(l2_res.json()["items"][0]["aisle"], "Pantry & Baking")
        self.client.delete(f"/api/shopping-lists/{l2_id}")

        # Merge a second recipe's beef into the same item -> returns both recipe chips
        recipe2 = Recipe.objects.create(title="Chili")
        merge_res = self.client.post(
            f"/api/shopping-lists/{list_id}/items",
            data=json.dumps(
                {
                    "items": [
                        {"quantity": "2", "unit": "pound", "name": "beef", "recipe_id": recipe2.id},
                    ]
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(merge_res.status_code, 201)
        merged_beef = next(
            it for it in merge_res.json()["items"] if it["name"] == "beef"
        )
        self.assertEqual(merged_beef["quantity"], "3")
        self.assertEqual(
            merged_beef["recipes"],
            [
                {"id": recipe.id, "title": "Tacos"},
                {"id": recipe2.id, "title": "Chili"},
            ],
        )

        # Toggle checked on first item
        p_res = self.client.patch(
            f"/api/shopping-lists/{list_id}/items/{items[0]['id']}",
            data=json.dumps({"checked": True}),
            content_type="application/json",
        )
        self.assertEqual(p_res.status_code, 200)
        self.assertTrue(p_res.json()["checked"])

        # List summary reflects counts
        summary = self.client.get("/api/shopping-lists").json()
        self.assertEqual(summary[0]["item_count"], 2)
        self.assertEqual(summary[0]["checked_count"], 1)

        # Clear checked leaves only unchecked manual item
        c_res = self.client.delete(f"/api/shopping-lists/{list_id}/checked")
        self.assertEqual(c_res.status_code, 200)
        self.assertEqual([i["name"] for i in c_res.json()["items"]], ["paper towels"])

        # Delete single item and then list
        del_item = self.client.delete(
            f"/api/shopping-lists/{list_id}/items/{items[1]['id']}"
        )
        self.assertEqual(del_item.status_code, 204)
        self.assertEqual(
            self.client.delete(f"/api/shopping-lists/{list_id}").status_code, 204
        )
        self.assertEqual(self.client.get(f"/api/shopping-lists/{list_id}").status_code, 404)

    def test_create_list_with_items_explicit_aisles_and_rename(self) -> None:
        # Reject invalid explicit aisle on create (and do not leave orphan list behind)
        bad_create = self.client.post(
            "/api/shopping-lists",
            data=json.dumps(
                {
                    "name": "Den Meeting Supplies",
                    "items": [{"name": "stickers", "aisle": "Not Real"}],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bad_create.status_code, 400)
        self.assertEqual(self.client.get("/api/shopping-lists").json(), [])

        # Create populated list with auto-categorized + explicitly categorized items
        create_res = self.client.post(
            "/api/shopping-lists",
            data=json.dumps(
                {
                    "name": "Den Meeting 1",
                    "items": [
                        {"name": "washable markers", "quantity": "2", "unit": "pack"},
                        {"name": "apple stickers", "quantity": "1", "unit": "sheet", "aisle": "crafts & office"},
                        {"name": "paracord", "quantity": "1", "unit": "roll"},
                        {"name": "graham crackers", "quantity": "2", "unit": "box"},
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201)
        payload = create_res.json()
        list_id = payload["id"]
        by_name = {it["name"]: it for it in payload["items"]}
        self.assertEqual(by_name["washable markers"]["aisle"], "Crafts & Office")
        self.assertEqual(by_name["apple stickers"]["aisle"], "Crafts & Office")
        self.assertEqual(by_name["paracord"]["aisle"], "Hardware & Outdoor")
        self.assertEqual(by_name["graham crackers"]["aisle"], "Snacks & Sweets")

        # Reject invalid explicit aisle on add-items
        bad_add = self.client.post(
            f"/api/shopping-lists/{list_id}/items",
            data=json.dumps({"items": [{"name": "tape", "aisle": "Bogus"}]}),
            content_type="application/json",
        )
        self.assertEqual(bad_add.status_code, 400)

        # Rename shopping list via PATCH
        rename_bad = self.client.patch(
            f"/api/shopping-lists/{list_id}",
            data=json.dumps({"name": "   "}),
            content_type="application/json",
        )
        self.assertEqual(rename_bad.status_code, 400)

        rename_ok = self.client.patch(
            f"/api/shopping-lists/{list_id}",
            data=json.dumps({"name": "Den Meeting 1 - Craft Night"}),
            content_type="application/json",
        )
        self.assertEqual(rename_ok.status_code, 200)
        self.assertEqual(rename_ok.json()["name"], "Den Meeting 1 - Craft Night")
        self.assertEqual(rename_ok.json()["item_count"], 4)

    def test_merge_shopping_lists_endpoint_and_validation(self) -> None:
        r1 = Recipe.objects.create(title="Tacos")
        r2 = Recipe.objects.create(title="Chili")

        target_id = self.client.post(
            "/api/shopping-lists",
            data=json.dumps(
                {
                    "name": "Main List",
                    "items": [
                        {"quantity": "1", "unit": "lb", "name": "beef", "recipe_id": r1.id},
                        {"quantity": "1", "unit": "", "name": "lettuce"},
                    ],
                }
            ),
            content_type="application/json",
        ).json()["id"]

        source_id = self.client.post(
            "/api/shopping-lists",
            data=json.dumps(
                {
                    "name": "Extra List",
                    "items": [
                        {"quantity": "2", "unit": "pound", "name": "beef", "recipe_id": r2.id},
                        {"quantity": "2", "unit": "", "name": "limes"},
                    ],
                }
            ),
            content_type="application/json",
        ).json()["id"]

        # Method validation
        self.assertEqual(
            self.client.get(f"/api/shopping-lists/{target_id}/merge").status_code, 405
        )
        # Self-merge rejected
        self.assertEqual(
            self.client.post(
                f"/api/shopping-lists/{target_id}/merge",
                data=json.dumps({"source_list_id": target_id}),
                content_type="application/json",
            ).status_code,
            400,
        )
        # Missing/invalid source rejected
        self.assertEqual(
            self.client.post(
                f"/api/shopping-lists/{target_id}/merge",
                data=json.dumps({"source_list_id": True}),
                content_type="application/json",
            ).status_code,
            400,
        )
        # Nonexistent source/target rejected
        self.assertEqual(
            self.client.post(
                f"/api/shopping-lists/{target_id}/merge",
                data=json.dumps({"source_list_id": 99999}),
                content_type="application/json",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/shopping-lists/99999/merge",
                data=json.dumps({"source_list_id": source_id}),
                content_type="application/json",
            ).status_code,
            404,
        )

        # Merge keeping source list first
        keep_res = self.client.post(
            f"/api/shopping-lists/{target_id}/merge",
            data=json.dumps({"source_list_id": source_id, "delete_source": False}),
            content_type="application/json",
        )
        self.assertEqual(keep_res.status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/shopping-lists/{source_id}").status_code, 200
        )
        by_name = {it["name"]: it for it in keep_res.json()["items"]}
        self.assertEqual(by_name["beef"]["quantity"], "3")
        self.assertEqual(
            by_name["beef"]["recipes"],
            [{"id": r1.id, "title": "Tacos"}, {"id": r2.id, "title": "Chili"}],
        )
        self.assertIn("limes", by_name)
        self.assertIn("lettuce", by_name)

        # Merge with default delete_source=True deletes source list
        del_res = self.client.post(
            f"/api/shopping-lists/{target_id}/merge",
            data=json.dumps({"source_list_id": source_id}),
            content_type="application/json",
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/shopping-lists/{source_id}").status_code, 404
        )
        self.assertEqual(len(self.client.get("/api/shopping-lists").json()), 1)
