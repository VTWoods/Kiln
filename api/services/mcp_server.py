"""Embedded Model Context Protocol (MCP) server for Kiln."""

from __future__ import annotations

import ipaddress
import logging
from collections import OrderedDict
from datetime import date, timedelta
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Count, Q
from django.utils import timezone
from mcp.server.mcpserver import MCPServer

from api.models import (
    IngredientAisleOverride,
    MealPlanEntry,
    PantryStaple,
    Recipe,
    RecipeCategory,
    RecipeIngredient,
    ShoppingList,
    ShoppingListItem,
)
from api.services.aisle_categorizer import AISLES, DEFAULT_AISLE, normalize_aisle
from api.services.caster import DEFAULT_CAST_PORT, InvalidCastTargetError
from api.services.fetcher import validate_http_url
from api.services.ingredient_parser import parse_ingredient
from api.services.mcp_auth import (
    CloudflareAccessMCPMiddleware,
    CloudflareAccessVerifier,
    build_transport_security_settings,
)
from api.services.pantry_staples import get_pantry_staple_keys, is_ingredient_staple
from api.services.recipe_categories import (
    DEFAULT_MEAL_CATEGORIES,
    DEFAULT_RECIPE_CATEGORIES,
    DEFAULT_REGION_CATEGORIES,
    category_key,
    normalize_categories,
    sort_category_names,
)
from api.services.shopping_list_merger import (
    ingredient_merge_key,
    merge_shopping_list_items,
)
from api.views import (
    get_caster,
    get_category_suggester,
    get_image_store,
    get_importer,
)
from api.views.meal_plan import _monday_of_week, _parse_iso_date, _serialize_entry
from api.views.pantry_staples import _serialize_staple
from api.views.recipes import (
    _resolve_and_cache_image,
    _serialize_recipe,
    _sync_recipe_categories,
)
from api.views.shopping_lists import _serialize_item, _serialize_list

logger = logging.getLogger(__name__)

KILN_MCP_INSTRUCTIONS = (
    "Kiln is the user's personal recipe book, weekly meal planner, aisle-grouped "
    "shopping list manager, and Nest Hub Cook Mode caster. "
    "Use search_recipes before creating duplicate recipes; use add_recipe_to_shopping_list "
    "or add_meal_plan_to_shopping_list when adding recipes to a grocery list so pantry "
    "staples are filtered and recipe attribution is preserved. "
    "Meal plan weeks run Monday through Sunday."
)


async def _run_db(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Execute a synchronous Django ORM/service function safely off the event loop."""

    def _wrapped() -> Any:
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    return await sync_to_async(_wrapped, thread_sensitive=True)()


def _current_week_start() -> date:
    return _monday_of_week(timezone.localdate())


def _resolve_week_start(raw_week_start: str) -> date:
    cleaned = (raw_week_start or "").strip()
    if not cleaned:
        return _current_week_start()
    parsed = _parse_iso_date(cleaned)
    if parsed is None:
        raise ValueError("week_start must be a valid YYYY-MM-DD date")
    return _monday_of_week(parsed)


def _parse_ingredient_lines(lines: list[str]) -> list[dict[str, str]]:
    parsed_list: list[dict[str, str]] = []
    for raw in lines:
        text = str(raw or "").strip()
        if not text:
            continue
        parsed = parse_ingredient(text)
        name = (parsed.name or "").strip() or text
        parsed_list.append(
            {
                "name": name,
                "quantity": (parsed.quantity or "").strip(),
                "unit": (parsed.unit or "").strip(),
                "preparation": (parsed.preparation or "").strip(),
            }
        )
    return parsed_list


def _parse_shopping_lines(lines: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in lines:
        text = str(raw or "").strip()
        if not text:
            continue
        parsed = parse_ingredient(text)
        name = (parsed.name or "").strip() or text
        items.append(
            {
                "name": name,
                "quantity": (parsed.quantity or "").strip(),
                "unit": (parsed.unit or "").strip(),
                "recipe_id": None,
            }
        )
    return items


def _group_items_by_aisle(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    aisle_order = {aisle: idx for idx, aisle in enumerate(AISLES)}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        aisle = item.get("aisle") or DEFAULT_AISLE
        grouped.setdefault(aisle, []).append(item)

    ordered: dict[str, list[dict[str, Any]]] = OrderedDict()
    for aisle in sorted(grouped.keys(), key=lambda a: (aisle_order.get(a, 999), a)):
        ordered[aisle] = grouped[aisle]
    return ordered


def _serialize_shopping_list_for_mcp(shopping_list: ShoppingList) -> dict[str, Any]:
    payload = _serialize_list(shopping_list, include_items=True)
    payload["items_by_aisle"] = _group_items_by_aisle(payload.get("items", []))
    return payload


def _is_ip_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Synchronous domain handlers (invoked through _run_db by MCP tools)
# ---------------------------------------------------------------------------


def _search_recipes_sync(
    query: str = "", category: str = "", limit: int = 25
) -> dict[str, Any]:
    clamped_limit = max(1, min(int(limit or 25), 100))
    qs = Recipe.objects.prefetch_related("ingredients", "categories").order_by(
        "-created_at", "-id"
    )
    cat_filter = (category or "").strip()
    if cat_filter:
        qs = qs.filter(categories__name_key=category_key(cat_filter)).distinct()

    tokens = [tok.lower() for tok in (query or "").strip().split() if tok]
    matches: list[dict[str, Any]] = []
    total_matching = 0

    for recipe in qs:
        serialized = _serialize_recipe(recipe, include_ingredients=False)
        if tokens:
            haystack_parts = [
                serialized["title"],
                serialized["description"],
                *serialized["categories"],
                *serialized["ingredient_names"],
            ]
            haystack = " ".join(haystack_parts).lower()
            if not all(tok in haystack for tok in tokens):
                continue
        total_matching += 1
        if len(matches) < clamped_limit:
            matches.append(
                {
                    "id": serialized["id"],
                    "title": serialized["title"],
                    "description": serialized["description"],
                    "servings": serialized["servings"],
                    "prep_minutes": serialized["prep_minutes"],
                    "cook_minutes": serialized["cook_minutes"],
                    "categories": serialized["categories"],
                    "ingredient_count": serialized["ingredient_count"],
                    "ingredient_names": serialized["ingredient_names"],
                    "source_url": serialized["source_url"],
                }
            )

    return {
        "total_matching": total_matching,
        "returned": len(matches),
        "recipes": matches,
    }


def _get_recipe_sync(recipe_id: int) -> dict[str, Any]:
    try:
        recipe = Recipe.objects.prefetch_related("ingredients", "categories").get(
            pk=int(recipe_id)
        )
    except (Recipe.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Recipe {recipe_id} not found") from exc
    return _serialize_recipe(recipe, include_ingredients=True)


def _import_recipe_from_url_sync(
    url: str, categories: list[str] | None = None
) -> dict[str, Any]:
    cleaned_url = validate_http_url((url or "").strip())
    preview = get_importer().import_url(cleaned_url)

    store = get_image_store()
    image_url = ""
    newly_cached = False
    if preview.image_url:
        try:
            image_url, newly_cached = _resolve_and_cache_image(
                store, preview.image_url, preview.source_url or cleaned_url
            )
        except Exception as exc:
            logger.warning("MCP import could not cache cover image for %s: %s", cleaned_url, exc)

    final_categories = normalize_categories(categories or [])
    if not final_categories:
        used_names = list(
            RecipeCategory.objects.filter(recipes__isnull=False)
            .distinct()
            .values_list("name", flat=True)
        )
        available = sort_category_names([*DEFAULT_RECIPE_CATEGORIES, *used_names])
        try:
            suggestion = get_category_suggester().suggest(
                title=preview.title,
                description=preview.description,
                ingredients=[ing.name for ing in preview.ingredients if ing.name],
                source_url=preview.source_url or cleaned_url,
                existing_categories=preview.categories or [],
                available_categories=available,
            )
            final_categories = normalize_categories(suggestion.categories)
        except Exception as exc:
            logger.warning("MCP category suggestion failed for %s: %s", cleaned_url, exc)
            final_categories = normalize_categories(preview.categories or [])

    try:
        with transaction.atomic():
            recipe = Recipe.objects.create(
                title=preview.title.strip() or "Untitled Recipe",
                description=(preview.description or "").strip(),
                instructions=(preview.instructions or "").strip(),
                servings=max(int(preview.servings or 1), 1),
                prep_minutes=max(int(preview.prep_minutes or 0), 0),
                cook_minutes=max(int(preview.cook_minutes or 0), 0),
                source_url=preview.source_url or cleaned_url,
                image_url=image_url,
            )
            if preview.ingredients:
                RecipeIngredient.objects.bulk_create(
                    [
                        RecipeIngredient(
                            recipe=recipe,
                            name=ing.name.strip(),
                            quantity=(ing.quantity or "").strip(),
                            unit=(ing.unit or "").strip(),
                            preparation=(ing.preparation or "").strip(),
                            sort_order=idx,
                        )
                        for idx, ing in enumerate(preview.ingredients)
                        if ing.name and ing.name.strip()
                    ]
                )
            if final_categories:
                _sync_recipe_categories(recipe, final_categories)
    except Exception:
        if newly_cached:
            store.delete_local(image_url)
        raise

    recipe = Recipe.objects.prefetch_related("ingredients", "categories").get(pk=recipe.pk)
    return _serialize_recipe(recipe, include_ingredients=True)


def _create_recipe_sync(
    title: str,
    ingredients: list[str],
    instructions: str = "",
    description: str = "",
    servings: int = 1,
    prep_minutes: int = 0,
    cook_minutes: int = 0,
    categories: list[str] | None = None,
    source_url: str = "",
) -> dict[str, Any]:
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise ValueError("Recipe title is required")

    cleaned_url = (source_url or "").strip()
    if cleaned_url:
        cleaned_url = validate_http_url(cleaned_url)

    parsed_ingredients = _parse_ingredient_lines(ingredients or [])
    cleaned_categories = normalize_categories(categories or [])

    with transaction.atomic():
        recipe = Recipe.objects.create(
            title=cleaned_title,
            description=(description or "").strip(),
            instructions=(instructions or "").strip(),
            servings=max(int(servings or 1), 1),
            prep_minutes=max(int(prep_minutes or 0), 0),
            cook_minutes=max(int(cook_minutes or 0), 0),
            source_url=cleaned_url,
            image_url="",
        )
        if parsed_ingredients:
            RecipeIngredient.objects.bulk_create(
                [
                    RecipeIngredient(
                        recipe=recipe,
                        name=ing["name"],
                        quantity=ing["quantity"],
                        unit=ing["unit"],
                        preparation=ing["preparation"],
                        sort_order=idx,
                    )
                    for idx, ing in enumerate(parsed_ingredients)
                ]
            )
        if cleaned_categories:
            _sync_recipe_categories(recipe, cleaned_categories)

    recipe = Recipe.objects.prefetch_related("ingredients", "categories").get(pk=recipe.pk)
    return _serialize_recipe(recipe, include_ingredients=True)


def _update_recipe_sync(
    recipe_id: int,
    title: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    servings: int | None = None,
    prep_minutes: int | None = None,
    cook_minutes: int | None = None,
    categories: list[str] | None = None,
    ingredients: list[str] | None = None,
) -> dict[str, Any]:
    try:
        recipe = Recipe.objects.get(pk=int(recipe_id))
    except (Recipe.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Recipe {recipe_id} not found") from exc

    with transaction.atomic():
        if title is not None:
            cleaned_title = title.strip()
            if not cleaned_title:
                raise ValueError("Recipe title cannot be empty")
            recipe.title = cleaned_title
        if description is not None:
            recipe.description = description.strip()
        if instructions is not None:
            recipe.instructions = instructions.strip()
        if servings is not None:
            recipe.servings = max(int(servings), 1)
        if prep_minutes is not None:
            recipe.prep_minutes = max(int(prep_minutes), 0)
        if cook_minutes is not None:
            recipe.cook_minutes = max(int(cook_minutes), 0)
        recipe.save()

        if ingredients is not None:
            parsed_ingredients = _parse_ingredient_lines(ingredients)
            recipe.ingredients.all().delete()
            if parsed_ingredients:
                RecipeIngredient.objects.bulk_create(
                    [
                        RecipeIngredient(
                            recipe=recipe,
                            name=ing["name"],
                            quantity=ing["quantity"],
                            unit=ing["unit"],
                            preparation=ing["preparation"],
                            sort_order=idx,
                        )
                        for idx, ing in enumerate(parsed_ingredients)
                    ]
                )

        if categories is not None:
            _sync_recipe_categories(recipe, categories)

    recipe = Recipe.objects.prefetch_related("ingredients", "categories").get(pk=recipe.pk)
    return _serialize_recipe(recipe, include_ingredients=True)


def _list_recipe_categories_sync() -> dict[str, Any]:
    used = list(
        RecipeCategory.objects.filter(recipes__isnull=False)
        .distinct()
        .values_list("name", flat=True)
    )
    all_categories = sort_category_names([*DEFAULT_RECIPE_CATEGORIES, *used])
    return {
        "categories": all_categories,
        "meal_categories": list(DEFAULT_MEAL_CATEGORIES),
        "region_categories": list(DEFAULT_REGION_CATEGORIES),
    }


def _get_meal_plan_sync(week_start: str = "") -> dict[str, Any]:
    start = _resolve_week_start(week_start)
    end = start + timedelta(days=6)
    entries = list(
        MealPlanEntry.objects.filter(date__range=(start, end))
        .select_related("recipe")
        .prefetch_related("recipe__categories")
        .annotate(annotated_ingredient_count=Count("recipe__ingredients"))
        .order_by("date", "sort_order", "id")
    )
    return {
        "today": timezone.localdate().isoformat(),
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "entries": [_serialize_entry(e) for e in entries],
    }


def _add_meal_plan_entry_sync(
    date_str: str, recipe_id: int, notes: str = ""
) -> dict[str, Any]:
    target_date = _parse_iso_date(date_str)
    if target_date is None:
        raise ValueError("date must be a valid YYYY-MM-DD date")
    try:
        recipe = Recipe.objects.get(pk=int(recipe_id))
    except (Recipe.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Recipe {recipe_id} not found") from exc

    next_sort = MealPlanEntry.objects.filter(date=target_date).count()
    entry = MealPlanEntry.objects.create(
        date=target_date,
        recipe=recipe,
        notes=(notes or "").strip(),
        sort_order=next_sort,
    )
    return _serialize_entry(entry)


def _remove_meal_plan_entry_sync(entry_id: int) -> dict[str, Any]:
    deleted, _ = MealPlanEntry.objects.filter(pk=int(entry_id)).delete()
    if deleted == 0:
        raise ValueError(f"Meal plan entry {entry_id} not found")
    return {"removed": True, "entry_id": int(entry_id)}


def _get_meal_plan_ingredients_sync(week_start: str = "") -> dict[str, Any]:
    start = _resolve_week_start(week_start)
    target_dates = [start + timedelta(days=i) for i in range(7)]
    entries = list(
        MealPlanEntry.objects.filter(date__in=target_dates)
        .select_related("recipe")
        .prefetch_related("recipe__ingredients", "recipe__categories")
        .order_by("date", "sort_order", "id")
    )

    staple_keys = get_pantry_staple_keys()
    ingredients_payload: list[dict[str, Any]] = []
    for entry in entries:
        recipe = entry.recipe
        for ing in recipe.ingredients.all().order_by("sort_order", "id"):
            ingredients_payload.append(
                {
                    "entry_id": entry.id,
                    "date": entry.date.isoformat(),
                    "recipe_id": recipe.id,
                    "recipe_title": recipe.title,
                    "name": ing.name,
                    "quantity": ing.quantity,
                    "unit": ing.unit,
                    "preparation": ing.preparation,
                    "is_pantry_staple": is_ingredient_staple(
                        ing.name, unit=ing.unit, staple_keys=staple_keys
                    ),
                }
            )

    return {
        "week_start": start.isoformat(),
        "week_end": target_dates[-1].isoformat(),
        "entry_count": len(entries),
        "ingredients": ingredients_payload,
    }


def _list_shopping_lists_sync() -> dict[str, Any]:
    qs = ShoppingList.objects.annotate(
        annotated_item_count=Count("items"),
        annotated_checked_count=Count("items", filter=Q(items__checked=True)),
    ).order_by("created_at", "id")
    lists = [_serialize_list(sl, include_items=False) for sl in qs]
    return {"shopping_lists": lists}


def _get_shopping_list_sync(list_id: int) -> dict[str, Any]:
    try:
        sl = ShoppingList.objects.get(pk=int(list_id))
    except (ShoppingList.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Shopping list {list_id} not found") from exc
    return _serialize_shopping_list_for_mcp(sl)


def _create_shopping_list_sync(
    name: str, items: list[str] | None = None
) -> dict[str, Any]:
    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise ValueError("Shopping list name is required")

    parsed_items = _parse_shopping_lines(items or [])
    with transaction.atomic():
        created = ShoppingList.objects.create(name=cleaned_name)
        if parsed_items:
            merge_shopping_list_items(created, parsed_items)
            created.refresh_from_db()

    return _serialize_shopping_list_for_mcp(created)


def _add_items_to_shopping_list_sync(
    list_id: int, items: list[str]
) -> dict[str, Any]:
    try:
        sl = ShoppingList.objects.get(pk=int(list_id))
    except (ShoppingList.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Shopping list {list_id} not found") from exc

    parsed_items = _parse_shopping_lines(items or [])
    if not parsed_items:
        raise ValueError("At least one non-empty item is required")

    merge_shopping_list_items(sl, parsed_items)
    sl.refresh_from_db()
    return _serialize_shopping_list_for_mcp(sl)


def _add_recipe_to_shopping_list_sync(
    list_id: int, recipe_id: int, include_pantry_staples: bool = False
) -> dict[str, Any]:
    try:
        sl = ShoppingList.objects.get(pk=int(list_id))
    except (ShoppingList.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Shopping list {list_id} not found") from exc

    try:
        recipe = Recipe.objects.prefetch_related("ingredients").get(pk=int(recipe_id))
    except (Recipe.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Recipe {recipe_id} not found") from exc

    staple_keys = get_pantry_staple_keys()
    incoming: list[dict[str, Any]] = []
    skipped_staples: list[str] = []

    for ing in recipe.ingredients.all().order_by("sort_order", "id"):
        if not ing.name.strip():
            continue
        if not include_pantry_staples and is_ingredient_staple(
            ing.name, unit=ing.unit, staple_keys=staple_keys
        ):
            skipped_staples.append(ing.name)
            continue
        incoming.append(
            {
                "name": ing.name,
                "quantity": ing.quantity,
                "unit": ing.unit,
                "recipe_id": recipe.id,
            }
        )

    if incoming:
        merge_shopping_list_items(sl, incoming)
        sl.refresh_from_db()

    result = _serialize_shopping_list_for_mcp(sl)
    result["added_ingredient_count"] = len(incoming)
    result["skipped_pantry_staples"] = skipped_staples
    return result


def _add_meal_plan_to_shopping_list_sync(
    list_id: int, week_start: str = "", include_pantry_staples: bool = False
) -> dict[str, Any]:
    try:
        sl = ShoppingList.objects.get(pk=int(list_id))
    except (ShoppingList.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Shopping list {list_id} not found") from exc

    start = _resolve_week_start(week_start)
    end = start + timedelta(days=6)
    entries = list(
        MealPlanEntry.objects.filter(date__range=(start, end))
        .select_related("recipe")
        .prefetch_related("recipe__ingredients")
        .order_by("date", "sort_order", "id")
    )
    if not entries:
        return {
            **_serialize_shopping_list_for_mcp(sl),
            "week_start": start.isoformat(),
            "week_end": end.isoformat(),
            "recipes_added": [],
            "added_ingredient_count": 0,
            "skipped_pantry_staples": [],
        }

    staple_keys = get_pantry_staple_keys()
    incoming: list[dict[str, Any]] = []
    skipped_staples: list[str] = []
    recipes_added: list[str] = []

    for entry in entries:
        recipe = entry.recipe
        recipes_added.append(recipe.title)
        for ing in recipe.ingredients.all().order_by("sort_order", "id"):
            if not ing.name.strip():
                continue
            if not include_pantry_staples and is_ingredient_staple(
                ing.name, unit=ing.unit, staple_keys=staple_keys
            ):
                if ing.name not in skipped_staples:
                    skipped_staples.append(ing.name)
                continue
            incoming.append(
                {
                    "name": ing.name,
                    "quantity": ing.quantity,
                    "unit": ing.unit,
                    "recipe_id": recipe.id,
                }
            )

    if incoming:
        merge_shopping_list_items(sl, incoming)
        sl.refresh_from_db()

    result = _serialize_shopping_list_for_mcp(sl)
    result["week_start"] = start.isoformat()
    result["week_end"] = end.isoformat()
    result["recipes_added"] = recipes_added
    result["added_ingredient_count"] = len(incoming)
    result["skipped_pantry_staples"] = skipped_staples
    return result


def _update_shopping_list_item_sync(
    list_id: int,
    item_id: int,
    checked: bool | None = None,
    name: str | None = None,
    quantity: str | None = None,
    unit: str | None = None,
    aisle: str | None = None,
) -> dict[str, Any]:
    try:
        item = (
            ShoppingListItem.objects.select_related("recipe")
            .prefetch_related("recipes")
            .get(pk=int(item_id), shopping_list_id=int(list_id))
        )
    except (ShoppingListItem.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(
            f"Shopping list item {item_id} not found in list {list_id}"
        ) from exc

    if name is not None and name.strip():
        item.name = name.strip()
    if quantity is not None:
        item.quantity = quantity.strip()
    if unit is not None:
        item.unit = unit.strip()
    if aisle is not None:
        valid_aisle = normalize_aisle(aisle)
        if valid_aisle is None:
            raise ValueError(
                f"Invalid aisle {aisle!r}. Valid aisles: {', '.join(AISLES)}"
            )
        item.aisle = valid_aisle
        merge_key = ingredient_merge_key(item.name)
        if merge_key:
            IngredientAisleOverride.objects.update_or_create(
                ingredient_key=merge_key,
                defaults={"aisle": valid_aisle},
            )
    if checked is not None:
        item.checked = bool(checked)

    item.save()
    ShoppingList.objects.filter(pk=int(list_id)).update(updated_at=timezone.now())
    return _serialize_item(item)


def _clear_checked_items_sync(list_id: int) -> dict[str, Any]:
    try:
        sl = ShoppingList.objects.get(pk=int(list_id))
    except (ShoppingList.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Shopping list {list_id} not found") from exc

    _, deleted_by_model = sl.items.filter(checked=True).delete()
    cleared_count = deleted_by_model.get(ShoppingListItem._meta.label, 0)
    sl.updated_at = timezone.now()
    sl.save(update_fields=["updated_at"])
    result = _serialize_shopping_list_for_mcp(sl)
    result["cleared_count"] = cleared_count
    return result


def _list_pantry_staples_sync() -> dict[str, Any]:
    staples = PantryStaple.objects.all().order_by("name", "id")
    return {"pantry_staples": [_serialize_staple(s) for s in staples]}


def _list_cast_devices_sync() -> dict[str, Any]:
    devices = get_caster().discover(timeout=3.0)
    return {"devices": [d.to_dict() for d in devices]}


def _cast_recipe_sync(recipe_id: int, device_name_or_host: str) -> dict[str, Any]:
    try:
        recipe = Recipe.objects.get(pk=int(recipe_id))
    except (Recipe.DoesNotExist, ValueError, TypeError) as exc:
        raise ValueError(f"Recipe {recipe_id} not found") from exc

    target = (device_name_or_host or "").strip()
    if not target:
        raise ValueError("device_name_or_host is required")

    caster = get_caster()
    host = ""
    port = DEFAULT_CAST_PORT
    device_name = target

    if _is_ip_address(target):
        host = target
    else:
        devices = caster.discover(timeout=3.0)
        needle = target.lower()
        exact = [d for d in devices if d.name.strip().lower() == needle]
        partial = [d for d in devices if needle in d.name.strip().lower()]
        matches = exact or partial
        if not matches:
            available = ", ".join(d.name for d in devices) or "none found"
            raise ValueError(
                f"No Cast device matching {target!r}. Available devices: {available}"
            )
        chosen = matches[0]
        host = chosen.host
        port = chosen.port or DEFAULT_CAST_PORT
        device_name = chosen.name

    base_url = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    if not base_url:
        base_url = "http://127.0.0.1:8080"
    cook_url = f"{base_url}/api/cast/recipes/{recipe.id}/view"

    try:
        resolved_url = caster.cast_url(host, port, cook_url)
    except InvalidCastTargetError as exc:
        raise ValueError(str(exc)) from exc

    return {
        "status": "ok",
        "recipe_id": recipe.id,
        "recipe_title": recipe.title,
        "device_name": device_name,
        "host": host,
        "url": resolved_url,
    }


# ---------------------------------------------------------------------------
# MCPServer definition & tool registration
# ---------------------------------------------------------------------------


def create_kiln_mcp_server() -> MCPServer:
    """Create and configure the Kiln MCPServer with all recipe/plan/list/cast tools."""
    server = MCPServer(
        name="Kiln",
        title="Kiln Cooking & Grocery Assistant",
        description=(
            "Interact with your personal Kiln recipe book, weekly meal planner, "
            "aisle-grouped shopping lists, pantry staples, and Nest Hub Cook Mode caster."
        ),
        instructions=KILN_MCP_INSTRUCTIONS,
    )

    @server.tool()
    async def search_recipes(
        query: str = "", category: str = "", limit: int = 25
    ) -> dict[str, Any]:
        """Search saved Kiln recipes by keywords (matches title, description, categories, and ingredients) and/or category name."""
        return await _run_db(_search_recipes_sync, query, category, limit)

    @server.tool()
    async def get_recipe(recipe_id: int) -> dict[str, Any]:
        """Get full details for a Kiln recipe by ID, including parsed ingredients (with pantry-staple flags), instructions, servings, and prep/cook times."""
        return await _run_db(_get_recipe_sync, recipe_id)

    @server.tool()
    async def import_recipe_from_url(
        url: str, categories: list[str] | None = None
    ) -> dict[str, Any]:
        """Scrape a recipe from a public web URL and save it into Kiln (automatically parses ingredients, caches cover photo, and assigns categories)."""
        return await _run_db(_import_recipe_from_url_sync, url, categories)

    @server.tool()
    async def create_recipe(
        title: str,
        ingredients: list[str],
        instructions: str = "",
        description: str = "",
        servings: int = 1,
        prep_minutes: int = 0,
        cook_minutes: int = 0,
        categories: list[str] | None = None,
        source_url: str = "",
    ) -> dict[str, Any]:
        """Create and save a new recipe in Kiln. Pass ingredients as natural strings like '2 cups diced yellow onion' and they will be parsed automatically."""
        return await _run_db(
            _create_recipe_sync,
            title,
            ingredients,
            instructions,
            description,
            servings,
            prep_minutes,
            cook_minutes,
            categories,
            source_url,
        )

    @server.tool()
    async def update_recipe(
        recipe_id: int,
        title: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        servings: int | None = None,
        prep_minutes: int | None = None,
        cook_minutes: int | None = None,
        categories: list[str] | None = None,
        ingredients: list[str] | None = None,
    ) -> dict[str, Any]:
        """Update specific fields of an existing Kiln recipe. Only provided (non-null) fields are modified."""
        return await _run_db(
            _update_recipe_sync,
            recipe_id,
            title,
            description,
            instructions,
            servings,
            prep_minutes,
            cook_minutes,
            categories,
            ingredients,
        )

    @server.tool()
    async def list_recipe_categories() -> dict[str, Any]:
        """List all available Kiln recipe categories (default meal/cuisine tags plus any custom categories)."""
        return await _run_db(_list_recipe_categories_sync)

    @server.tool()
    async def get_meal_plan(week_start: str = "") -> dict[str, Any]:
        """Get the Monday-Sunday weekly meal plan entries. Leave week_start blank for the current week, or pass any YYYY-MM-DD date within the target week."""
        return await _run_db(_get_meal_plan_sync, week_start)

    @server.tool()
    async def add_meal_plan_entry(
        date: str, recipe_id: int, notes: str = ""
    ) -> dict[str, Any]:
        """Schedule a Kiln recipe on a specific calendar date (YYYY-MM-DD) in the meal plan."""
        return await _run_db(_add_meal_plan_entry_sync, date, recipe_id, notes)

    @server.tool()
    async def remove_meal_plan_entry(entry_id: int) -> dict[str, Any]:
        """Remove a scheduled entry from the meal plan by entry_id."""
        return await _run_db(_remove_meal_plan_entry_sync, entry_id)

    @server.tool()
    async def get_meal_plan_ingredients(week_start: str = "") -> dict[str, Any]:
        """List all ingredients needed across a week's meal plan (defaults to the current week), including pantry-staple flags."""
        return await _run_db(_get_meal_plan_ingredients_sync, week_start)

    @server.tool()
    async def list_shopping_lists() -> dict[str, Any]:
        """List all Kiln shopping lists with item counts and checked counts."""
        return await _run_db(_list_shopping_lists_sync)

    @server.tool()
    async def get_shopping_list(list_id: int) -> dict[str, Any]:
        """Get all items on a Kiln shopping list, grouped by grocery aisle and showing checked status and contributing recipes."""
        return await _run_db(_get_shopping_list_sync, list_id)

    @server.tool()
    async def create_shopping_list(
        name: str, items: list[str] | None = None
    ) -> dict[str, Any]:
        """Create a new Kiln shopping list, optionally populated with initial item strings (e.g. ['2 lbs chicken breast', 'whole milk'])."""
        return await _run_db(_create_shopping_list_sync, name, items)

    @server.tool()
    async def add_items_to_shopping_list(
        list_id: int, items: list[str]
    ) -> dict[str, Any]:
        """Add one or more item strings (e.g. ['1 lb carrots', 'paper towels']) to an existing shopping list with automatic aisle categorization and quantity merging."""
        return await _run_db(_add_items_to_shopping_list_sync, list_id, items)

    @server.tool()
    async def add_recipe_to_shopping_list(
        list_id: int, recipe_id: int, include_pantry_staples: bool = False
    ) -> dict[str, Any]:
        """Add a recipe's ingredients to a shopping list with recipe attribution and smart quantity merging. Skips pantry staples by default."""
        return await _run_db(
            _add_recipe_to_shopping_list_sync,
            list_id,
            recipe_id,
            include_pantry_staples,
        )

    @server.tool()
    async def add_meal_plan_to_shopping_list(
        list_id: int, week_start: str = "", include_pantry_staples: bool = False
    ) -> dict[str, Any]:
        """Add all ingredients from a weekly meal plan (defaults to current week) into a shopping list. Skips pantry staples by default."""
        return await _run_db(
            _add_meal_plan_to_shopping_list_sync,
            list_id,
            week_start,
            include_pantry_staples,
        )

    @server.tool()
    async def update_shopping_list_item(
        list_id: int,
        item_id: int,
        checked: bool | None = None,
        name: str | None = None,
        quantity: str | None = None,
        unit: str | None = None,
        aisle: str | None = None,
    ) -> dict[str, Any]:
        """Update a shopping list item (check/uncheck it, edit name/quantity/unit, or move it to another aisle, which Kiln remembers for future additions)."""
        return await _run_db(
            _update_shopping_list_item_sync,
            list_id,
            item_id,
            checked,
            name,
            quantity,
            unit,
            aisle,
        )

    @server.tool()
    async def clear_checked_items(list_id: int) -> dict[str, Any]:
        """Remove all checked-off items from a shopping list."""
        return await _run_db(_clear_checked_items_sync, list_id)

    @server.tool()
    async def list_pantry_staples() -> dict[str, Any]:
        """List all household pantry staples configured in Kiln."""
        return await _run_db(_list_pantry_staples_sync)

    @server.tool()
    async def list_cast_devices() -> dict[str, Any]:
        """Discover Google Nest Hub / Chromecast display devices on the local network."""
        return await _run_db(_list_cast_devices_sync)

    @server.tool()
    async def cast_recipe(
        recipe_id: int, device_name_or_host: str
    ) -> dict[str, Any]:
        """Cast a Kiln recipe in touch-friendly Cook Mode to a Nest Hub / Chromecast by friendly name (e.g. 'Kitchen display') or IP address."""
        return await _run_db(_cast_recipe_sync, recipe_id, device_name_or_host)

    return server


def build_mcp_http_app(
    *,
    allowed_hosts: list[str] | None = None,
    cf_verifier: CloudflareAccessVerifier | None = None,
    cf_team_domain: str | None = None,
    cf_audience: str | None = None,
) -> Any:
    """Build the stateless StreamableHTTP ASGI app wrapped with Cloudflare Access JWT verification."""
    mcp_server = create_kiln_mcp_server()
    raw_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=build_transport_security_settings(allowed_hosts),
    )
    return CloudflareAccessMCPMiddleware(
        raw_app,
        verifier=cf_verifier,
        team_domain=cf_team_domain,
        audience=cf_audience,
    )
