from __future__ import annotations

import logging
import mimetypes
import re
from typing import Any
from urllib.parse import urlencode

from django.db import transaction
from django.http import FileResponse, HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from api.models import Recipe, RecipeCategory, RecipeIngredient
from api.services.fetcher import (
    DEFAULT_MAX_IMAGE_BYTES,
    FetchFailedError,
    InvalidURLError,
    ParseFailedError,
    validate_http_url,
)
from api.services.images import ImageStore, is_local_image_url
from api.services.import_drafts import draft_store
from api.services.ingredient_parser import parse_ingredient
from api.services.pantry_staples import get_pantry_staple_keys, is_ingredient_staple
from api.services.photo_extractor import (
    MAX_PHOTO_IMPORT_FILES,
    PhotoExtractorUnavailableError,
)
from api.services.recipe_categories import (
    DEFAULT_MEAL_CATEGORIES,
    DEFAULT_RECIPE_CATEGORIES,
    DEFAULT_REGION_CATEGORIES,
    category_key,
    normalize_categories,
    sort_category_names,
)
from api.views import (
    get_category_suggester,
    get_image_store,
    get_importer,
    get_photo_extractor,
    iso_timestamp,
    parse_json_body,
    parse_positive_int,
)

logger = logging.getLogger(__name__)


def _serialize_ingredient(
    ing: RecipeIngredient, *, staple_keys: set[str] | None = None
) -> dict[str, Any]:
    return {
        "id": ing.id,
        "recipe_id": ing.recipe_id,
        "name": ing.name,
        "quantity": ing.quantity,
        "unit": ing.unit,
        "preparation": ing.preparation,
        "sort_order": ing.sort_order,
        "is_pantry_staple": is_ingredient_staple(
            ing.name, unit=ing.unit, staple_keys=staple_keys
        ),
    }


def _serialize_recipe_categories(recipe: Recipe) -> list[str]:
    prefetched = getattr(recipe, "_prefetched_objects_cache", {}).get("categories")
    if prefetched is not None:
        return sort_category_names(c.name for c in prefetched)
    return sort_category_names(recipe.categories.values_list("name", flat=True))


def _sync_recipe_categories(recipe: Recipe, raw_names: list[str]) -> list[str]:
    cleaned = normalize_categories(raw_names)
    if not cleaned:
        recipe.categories.clear()
        return []

    key_to_name = {category_key(name): name for name in cleaned}
    existing = {
        cat.name_key: cat
        for cat in RecipeCategory.objects.filter(name_key__in=key_to_name.keys())
    }
    cats_to_set: list[RecipeCategory] = []
    for key, name in key_to_name.items():
        cat = existing.get(key)
        if cat is None:
            cat, _ = RecipeCategory.objects.get_or_create(
                name_key=key, defaults={"name": name}
            )
        cats_to_set.append(cat)

    recipe.categories.set(cats_to_set)
    return sort_category_names(c.name for c in cats_to_set)


def _serialize_recipe(
    recipe: Recipe,
    *,
    include_ingredients: bool = False,
    ingredient_count: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": recipe.id,
        "title": recipe.title,
        "description": recipe.description,
        "instructions": recipe.instructions,
        "servings": recipe.servings,
        "prep_minutes": recipe.prep_minutes,
        "cook_minutes": recipe.cook_minutes,
        "source_url": recipe.source_url,
        "image_url": recipe.image_url,
        "categories": _serialize_recipe_categories(recipe),
        "created_at": iso_timestamp(recipe.created_at),
        "updated_at": iso_timestamp(recipe.updated_at),
    }
    if include_ingredients:
        ingredients = list(recipe.ingredients.all().order_by("sort_order", "id"))
        staple_keys = get_pantry_staple_keys()
        payload["ingredients"] = [
            _serialize_ingredient(i, staple_keys=staple_keys) for i in ingredients
        ]
        payload["ingredient_names"] = [i.name for i in ingredients if i.name]
        payload["ingredient_count"] = len(ingredients)
    else:
        prefetched = getattr(recipe, "_prefetched_objects_cache", {}).get("ingredients")
        if prefetched is not None:
            ingredient_names = [i.name for i in prefetched if i.name]
            payload["ingredient_names"] = ingredient_names
            payload["ingredient_count"] = (
                ingredient_count if ingredient_count is not None else len(prefetched)
            )
        else:
            payload["ingredient_names"] = []
            payload["ingredient_count"] = (
                ingredient_count
                if ingredient_count is not None
                else getattr(recipe, "annotated_ingredient_count", 0)
            )
    return payload


def _importer_error_response(exc: Exception) -> JsonResponse:
    logger.warning("recipe import error: %s", exc)
    if isinstance(exc, InvalidURLError):
        return JsonResponse({"error": str(exc)}, status=400)
    if isinstance(exc, ParseFailedError):
        return JsonResponse(
            {
                "error": (
                    "Could not extract recipe data from this page. "
                    "The site may not include supported recipe markup."
                )
            },
            status=422,
        )
    if isinstance(exc, FetchFailedError):
        msg = str(exc)
        if "HTTP 403" in msg:
            return JsonResponse(
                {
                    "error": (
                        "This site blocked automated fetching (HTTP 403). "
                        "Use the Paste HTML tab or the Save to Kiln bookmarklet instead."
                    ),
                    "blocked": True,
                },
                status=502,
            )
        return JsonResponse({"error": msg}, status=502)
    return JsonResponse({"error": str(exc)}, status=500)


def _validate_recipe_payload(data: dict[str, Any]) -> tuple[dict[str, Any] | None, JsonResponse | None]:
    title = str(data.get("title") or "").strip()
    if not title:
        return None, JsonResponse({"error": "recipe title is required"}, status=400)

    source_url = str(data.get("source_url") or "").strip()
    if source_url:
        try:
            source_url = validate_http_url(source_url)
        except InvalidURLError as exc:
            return None, JsonResponse({"error": str(exc)}, status=400)

    def _to_int(val: Any, default: int, minimum: int) -> int:
        try:
            n = int(val)
        except (TypeError, ValueError):
            return default
        return max(n, minimum)

    raw_ingredients = data.get("ingredients")
    ingredients: list[dict[str, str]] = []
    if isinstance(raw_ingredients, list):
        for item in raw_ingredients:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            ingredients.append(
                {
                    "name": name,
                    "quantity": str(item.get("quantity") or "").strip(),
                    "unit": str(item.get("unit") or "").strip(),
                    "preparation": str(item.get("preparation") or "").strip(),
                }
            )

    has_categories = "categories" in data
    raw_categories = data.get("categories")
    if has_categories and raw_categories is not None and not isinstance(raw_categories, list):
        return None, JsonResponse(
            {"error": "categories must be a list of strings"}, status=400
        )
    categories = (
        normalize_categories(raw_categories)
        if isinstance(raw_categories, list)
        else []
    )

    cleaned = {
        "title": title,
        "description": str(data.get("description") or "").strip(),
        "instructions": str(data.get("instructions") or "").strip(),
        "servings": _to_int(data.get("servings"), default=1, minimum=1),
        "prep_minutes": _to_int(data.get("prep_minutes"), default=0, minimum=0),
        "cook_minutes": _to_int(data.get("cook_minutes"), default=0, minimum=0),
        "source_url": source_url,
        "image_url": str(data.get("image_url") or "").strip(),
        "ingredients": ingredients,
        "categories": categories,
        "has_categories": has_categories,
    }
    return cleaned, None


def _resolve_and_cache_image(
    store: ImageStore, raw_image_url: str, source_url: str
) -> tuple[str, bool]:
    trimmed = raw_image_url.strip()
    if not trimmed:
        return "", False
    if is_local_image_url(trimmed):
        return trimmed, False
    validate_http_url(trimmed)
    local_path = store.save_from_url(trimmed, referer=source_url)
    return local_path, True


@csrf_exempt
def import_preview_view(request: HttpRequest) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    data, err_resp = parse_json_body(request)
    if err_resp is not None or data is None:
        return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

    raw_url = str(data.get("url") or "")
    raw_html = str(data.get("html") or "")
    try:
        importer = get_importer()
        if raw_html.strip():
            preview = importer.import_html(raw_url, raw_html.encode("utf-8"))
        else:
            preview = importer.import_url(raw_url)
    except Exception as exc:
        return _importer_error_response(exc)

    return JsonResponse(preview.to_dict(), status=200)


@csrf_exempt
def import_photo_view(request: HttpRequest) -> JsonResponse:
    """Extract a recipe preview from 1–3 uploaded photos using Gemini."""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    uploaded_files = list(request.FILES.getlist("images"))
    if not uploaded_files:
        single = request.FILES.get("image") or request.FILES.get("file")
        if single is not None:
            uploaded_files = [single]

    if not uploaded_files:
        return JsonResponse(
            {"error": "at least one recipe photo is required"}, status=400
        )
    if len(uploaded_files) > MAX_PHOTO_IMPORT_FILES:
        return JsonResponse(
            {"error": f"upload at most {MAX_PHOTO_IMPORT_FILES} photos at a time"},
            status=400,
        )

    image_payloads: list[tuple[bytes, str]] = []
    for idx, uploaded in enumerate(uploaded_files, start=1):
        if uploaded.size is not None and uploaded.size > DEFAULT_MAX_IMAGE_BYTES:
            return JsonResponse(
                {"error": f"photo #{idx} exceeds 10 MB limit"}, status=400
            )
        raw_bytes = uploaded.read(DEFAULT_MAX_IMAGE_BYTES + 1)
        if len(raw_bytes) > DEFAULT_MAX_IMAGE_BYTES:
            return JsonResponse(
                {"error": f"photo #{idx} exceeds 10 MB limit"}, status=400
            )
        content_type = getattr(uploaded, "content_type", "") or ""
        image_payloads.append((raw_bytes, content_type))

    hint = str(request.POST.get("hint") or "").strip()[:500]

    try:
        result = get_photo_extractor().extract(image_payloads, hint=hint)
    except PhotoExtractorUnavailableError as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except InvalidURLError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except ParseFailedError as exc:
        return JsonResponse({"error": str(exc)}, status=422)
    except FetchFailedError as exc:
        logger.warning("photo recipe extraction error: %s", exc)
        return JsonResponse({"error": str(exc)}, status=502)
    except Exception as exc:
        logger.exception("unexpected photo recipe extraction error")
        return JsonResponse({"error": str(exc)}, status=500)

    payload = result.recipe.to_dict()
    payload["model_used"] = result.model_used
    payload["fell_back"] = result.fell_back
    return JsonResponse(payload, status=200)


@csrf_exempt
def bookmarklet_import_view(request: HttpRequest) -> HttpResponse:
    """Receive URL + HTML via a browser bookmarklet POST, store a draft preview, and redirect into Kiln."""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    raw_url = ""
    raw_html = ""
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        data, err_resp = parse_json_body(request)
        if err_resp is not None or data is None:
            return err_resp or JsonResponse({"error": "invalid request body"}, status=400)
        raw_url = str(data.get("url") or "")
        raw_html = str(data.get("html") or "")
    else:
        raw_url = str(request.POST.get("url") or "")
        raw_html = str(request.POST.get("html") or "")

    try:
        preview = get_importer().import_html(raw_url, raw_html.encode("utf-8"))
    except Exception as exc:
        logger.warning("bookmarklet import error: %s", exc)
        err_msg = (
            "Could not extract recipe data from that page."
            if isinstance(exc, ParseFailedError)
            else str(exc)
        )
        qs = urlencode({"import_error": err_msg})
        resp = HttpResponse(status=303)
        resp["Location"] = f"/recipes?{qs}"
        return resp

    token = draft_store.save(preview)
    resp = HttpResponse(status=303)
    resp["Location"] = f"/recipes?import_draft={token}"
    return resp


def import_draft_view(request: HttpRequest, token: str) -> JsonResponse:
    if request.method != "GET":
        return JsonResponse({"error": "method not allowed"}, status=405)

    preview = draft_store.get(token.strip())
    if preview is None:
        return JsonResponse(
            {"error": "import draft expired or not found"}, status=404
        )
    return JsonResponse(preview.to_dict(), status=200)


def recipe_categories_view(request: HttpRequest) -> JsonResponse:
    """GET /api/recipes/categories -> curated defaults plus any custom categories in use."""
    if request.method != "GET":
        return JsonResponse({"error": "method not allowed"}, status=405)

    used_names = list(
        RecipeCategory.objects.filter(recipes__isnull=False)
        .distinct()
        .values_list("name", flat=True)
    )
    all_categories = sort_category_names([*DEFAULT_RECIPE_CATEGORIES, *used_names])
    return JsonResponse(
        {
            "defaults": list(DEFAULT_RECIPE_CATEGORIES),
            "meal_categories": list(DEFAULT_MEAL_CATEGORIES),
            "region_categories": list(DEFAULT_REGION_CATEGORIES),
            "categories": all_categories,
        },
        status=200,
    )


@csrf_exempt
def suggest_categories_view(request: HttpRequest) -> JsonResponse:
    """POST /api/recipes/suggest-categories -> suggest meal/dish & region categories with Gemini."""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    data, err_resp = parse_json_body(request)
    if err_resp is not None or data is None:
        return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

    title = str(data.get("title") or "").strip()
    description = str(data.get("description") or "").strip()
    source_url = str(data.get("source_url") or "").strip()

    raw_ingredients = data.get("ingredients")
    ingredient_names: list[str] = []
    if isinstance(raw_ingredients, list):
        for item in raw_ingredients:
            if isinstance(item, str) and item.strip():
                ingredient_names.append(item.strip())
            elif isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    ingredient_names.append(name)

    raw_existing = data.get("existing_categories")
    existing_categories = (
        [str(c) for c in raw_existing if isinstance(c, str)]
        if isinstance(raw_existing, list)
        else []
    )

    if not title and not description and not ingredient_names:
        return JsonResponse(
            {"error": "provide recipe title, description, or ingredients"},
            status=400,
        )

    used_names = list(
        RecipeCategory.objects.filter(recipes__isnull=False)
        .distinct()
        .values_list("name", flat=True)
    )
    available_categories = sort_category_names(
        [*DEFAULT_RECIPE_CATEGORIES, *used_names]
    )

    result = get_category_suggester().suggest(
        title=title,
        description=description,
        ingredients=ingredient_names,
        source_url=source_url,
        existing_categories=existing_categories,
        available_categories=available_categories,
    )
    return JsonResponse(
        {
            "categories": result.categories,
            "source": result.source,
            "model_used": result.model_used,
        },
        status=200,
    )


@csrf_exempt
def recipes_collection_view(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        qs = Recipe.objects.prefetch_related("ingredients", "categories").order_by(
            "-created_at", "-id"
        )
        cat_filter = request.GET.get("category", "").strip()
        if cat_filter:
            qs = qs.filter(categories__name_key=category_key(cat_filter)).distinct()
        return JsonResponse(
            [_serialize_recipe(r) for r in qs],
            safe=False,
            status=200,
        )

    if request.method == "POST":
        data, err_resp = parse_json_body(request)
        if err_resp is not None or data is None:
            return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

        cleaned, val_err = _validate_recipe_payload(data)
        if val_err is not None or cleaned is None:
            return val_err or JsonResponse({"error": "invalid recipe data"}, status=400)

        store = get_image_store()
        try:
            image_url, newly_cached = _resolve_and_cache_image(
                store, cleaned["image_url"], cleaned["source_url"]
            )
        except Exception as exc:
            return _importer_error_response(exc)

        try:
            with transaction.atomic():
                recipe = Recipe.objects.create(
                    title=cleaned["title"],
                    description=cleaned["description"],
                    instructions=cleaned["instructions"],
                    servings=cleaned["servings"],
                    prep_minutes=cleaned["prep_minutes"],
                    cook_minutes=cleaned["cook_minutes"],
                    source_url=cleaned["source_url"],
                    image_url=image_url,
                )
                if cleaned["ingredients"]:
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
                            for idx, ing in enumerate(cleaned["ingredients"])
                        ]
                    )
                if cleaned["categories"]:
                    _sync_recipe_categories(recipe, cleaned["categories"])
        except Exception:
            if newly_cached:
                store.delete_local(image_url)
            logger.exception("failed to save recipe")
            return JsonResponse({"error": "failed to save recipe"}, status=500)

        return JsonResponse(
            _serialize_recipe(recipe, include_ingredients=True),
            status=201,
        )

    return JsonResponse({"error": "method not allowed"}, status=405)


@csrf_exempt
def recipe_detail_view(request: HttpRequest, recipe_id: str) -> HttpResponse:
    rid, id_err = parse_positive_int(recipe_id, "recipe id")
    if id_err is not None or rid is None:
        return id_err or JsonResponse({"error": "invalid recipe id"}, status=400)

    if request.method == "GET":
        try:
            recipe = Recipe.objects.prefetch_related("ingredients", "categories").get(
                pk=rid
            )
        except Recipe.DoesNotExist:
            return JsonResponse({"error": "recipe not found"}, status=404)
        return JsonResponse(
            _serialize_recipe(recipe, include_ingredients=True), status=200
        )

    if request.method == "PATCH":
        data, err_resp = parse_json_body(request)
        if err_resp is not None or data is None:
            return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

        if "categories" not in data:
            return JsonResponse(
                {"error": "provide 'categories' to update"}, status=400
            )
        raw_categories = data.get("categories")
        if raw_categories is not None and not isinstance(raw_categories, list):
            return JsonResponse(
                {"error": "categories must be a list of strings"}, status=400
            )

        try:
            recipe = Recipe.objects.get(pk=rid)
        except Recipe.DoesNotExist:
            return JsonResponse({"error": "recipe not found"}, status=404)

        with transaction.atomic():
            _sync_recipe_categories(
                recipe, raw_categories if isinstance(raw_categories, list) else []
            )
            recipe.save(update_fields=["updated_at"])

        return JsonResponse(
            _serialize_recipe(recipe, include_ingredients=True), status=200
        )

    if request.method == "PUT":
        data, err_resp = parse_json_body(request)
        if err_resp is not None or data is None:
            return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

        cleaned, val_err = _validate_recipe_payload(data)
        if val_err is not None or cleaned is None:
            return val_err or JsonResponse({"error": "invalid recipe data"}, status=400)

        try:
            recipe = Recipe.objects.get(pk=rid)
        except Recipe.DoesNotExist:
            return JsonResponse({"error": "recipe not found"}, status=404)

        prev_image_url = recipe.image_url
        store = get_image_store()
        try:
            image_url, newly_cached = _resolve_and_cache_image(
                store, cleaned["image_url"], cleaned["source_url"]
            )
        except Exception as exc:
            return _importer_error_response(exc)

        try:
            with transaction.atomic():
                recipe.title = cleaned["title"]
                recipe.description = cleaned["description"]
                recipe.instructions = cleaned["instructions"]
                recipe.servings = cleaned["servings"]
                recipe.prep_minutes = cleaned["prep_minutes"]
                recipe.cook_minutes = cleaned["cook_minutes"]
                recipe.source_url = cleaned["source_url"]
                recipe.image_url = image_url
                recipe.save()

                recipe.ingredients.all().delete()
                if cleaned["ingredients"]:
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
                            for idx, ing in enumerate(cleaned["ingredients"])
                        ]
                    )
                if cleaned["has_categories"]:
                    _sync_recipe_categories(recipe, cleaned["categories"])
        except Exception:
            if newly_cached:
                store.delete_local(image_url)
            logger.exception("failed to update recipe %d", rid)
            return JsonResponse({"error": "failed to update recipe"}, status=500)

        if prev_image_url and prev_image_url != image_url:
            store.delete_local(prev_image_url)

        return JsonResponse(
            _serialize_recipe(recipe, include_ingredients=True), status=200
        )

    if request.method == "DELETE":
        try:
            recipe = Recipe.objects.get(pk=rid)
        except Recipe.DoesNotExist:
            return JsonResponse({"error": "recipe not found"}, status=404)

        prev_image_url = recipe.image_url
        recipe.delete()
        get_image_store().delete_local(prev_image_url)
        return HttpResponse(status=204)

    return JsonResponse({"error": "method not allowed"}, status=405)


_LEADING_BULLET_RE = re.compile(r"^\s*(?:[-*•·▪▸–—]+|\d+[.)])\s+")
_MAX_PARSE_LINES = 200


@csrf_exempt
def parse_ingredients_view(request: HttpRequest) -> JsonResponse:
    """Parse plain-text ingredient lines into structured quantity/unit/name/preparation rows."""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    data, err_resp = parse_json_body(request)
    if err_resp is not None or data is None:
        return err_resp or JsonResponse({"error": "invalid request body"}, status=400)

    raw_lines: list[str] = []
    if isinstance(data.get("lines"), list):
        raw_lines = [str(line) for line in data["lines"]]
    elif isinstance(data.get("text"), str):
        raw_lines = data["text"].splitlines()
    else:
        return JsonResponse(
            {"error": "provide 'text' or 'lines' to parse"}, status=400
        )

    cleaned_lines = [
        _LEADING_BULLET_RE.sub("", line).strip()
        for line in raw_lines
        if line and line.strip()
    ]
    if len(cleaned_lines) > _MAX_PARSE_LINES:
        return JsonResponse(
            {"error": f"too many lines (maximum {_MAX_PARSE_LINES})"}, status=400
        )

    parsed_rows: list[dict[str, str]] = []
    for line in cleaned_lines:
        parsed = parse_ingredient(line)
        if parsed.name:
            parsed_rows.append(
                {
                    "raw": parsed.raw,
                    "quantity": parsed.quantity,
                    "unit": parsed.unit,
                    "name": parsed.name,
                    "preparation": parsed.preparation,
                }
            )

    return JsonResponse({"ingredients": parsed_rows}, status=200)


@csrf_exempt
def upload_image_view(request: HttpRequest) -> JsonResponse:
    """Upload a recipe photo directly (e.g., from a phone camera/gallery) into local ImageStore."""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    uploaded = request.FILES.get("image") or request.FILES.get("file")
    if uploaded is None:
        return JsonResponse({"error": "image file is required"}, status=400)

    if uploaded.size is not None and uploaded.size > DEFAULT_MAX_IMAGE_BYTES:
        return JsonResponse({"error": "image exceeds 10 MB limit"}, status=400)

    raw_bytes = uploaded.read(DEFAULT_MAX_IMAGE_BYTES + 1)
    if len(raw_bytes) > DEFAULT_MAX_IMAGE_BYTES:
        return JsonResponse({"error": "image exceeds 10 MB limit"}, status=400)

    try:
        image_url = get_image_store().save_bytes(
            raw_bytes, content_type=getattr(uploaded, "content_type", "") or ""
        )
    except InvalidURLError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception:
        logger.exception("failed to store uploaded recipe image")
        return JsonResponse({"error": "failed to store uploaded image"}, status=500)

    return JsonResponse({"image_url": image_url}, status=201)


def serve_image_view(request: HttpRequest, filename: str) -> HttpResponse:
    if request.method not in ("GET", "HEAD"):
        return JsonResponse({"error": "method not allowed"}, status=405)

    store = get_image_store()
    path = store.file_path(filename)
    if path is None:
        return JsonResponse({"error": "invalid image filename"}, status=400)
    if not path.is_file():
        return JsonResponse({"error": "image not found"}, status=404)

    content_type, _ = mimetypes.guess_type(str(path))
    resp = FileResponse(
        path.open("rb"),
        content_type=content_type or "application/octet-stream",
    )
    resp["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp
