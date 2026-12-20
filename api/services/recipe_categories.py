"""Recipe category constants, normalization, and scraper/AI suggestion helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable

DEFAULT_MEAL_CATEGORIES: tuple[str, ...] = (
    "Breakfast",
    "Lunch",
    "Dinner",
    "Side Dish",
    "Appetizer",
    "Dessert",
    "Pasta",
    "Soup & Stew",
    "Salad",
    "Bread & Baking",
    "Sauce & Condiment",
    "Slow Cooker",
)

DEFAULT_REGION_CATEGORIES: tuple[str, ...] = (
    "American",
    "British",
    "Chinese",
    "Cuban",
    "French",
    "Indian",
    "Italian",
    "Japanese",
    "Korean",
    "Mediterranean",
    "Mexican",
    "Polish",
    "Thai",
)

DEFAULT_RECIPE_CATEGORIES: tuple[str, ...] = (
    *DEFAULT_MEAL_CATEGORIES,
    *DEFAULT_REGION_CATEGORIES,
)

MAX_CATEGORY_LENGTH = 50
MAX_CATEGORIES_PER_RECIPE = 15

_DEFAULT_BY_KEY: dict[str, str] = {
    name.casefold(): name for name in DEFAULT_RECIPE_CATEGORIES
}
_DEFAULT_ORDER: dict[str, int] = {
    name.casefold(): idx for idx, name in enumerate(DEFAULT_RECIPE_CATEGORIES)
}

# Common aliases returned by recipe websites (schema.org recipeCategory / recipeCuisine)
_CATEGORY_ALIASES: dict[str, str] = {
    # Meal / dish types
    "breakfast & brunch": "Breakfast",
    "breakfast and brunch": "Breakfast",
    "brunch": "Breakfast",
    "main": "Dinner",
    "mains": "Dinner",
    "main course": "Dinner",
    "main courses": "Dinner",
    "main dish": "Dinner",
    "main dishes": "Dinner",
    "entree": "Dinner",
    "entrees": "Dinner",
    "entrée": "Dinner",
    "entrées": "Dinner",
    "supper": "Dinner",
    "side": "Side Dish",
    "sides": "Side Dish",
    "side dishes": "Side Dish",
    "appetizers": "Appetizer",
    "starter": "Appetizer",
    "starters": "Appetizer",
    "snack": "Appetizer",
    "snacks": "Appetizer",
    "desserts": "Dessert",
    "sweet": "Dessert",
    "sweets": "Dessert",
    "pastas": "Pasta",
    "soup": "Soup & Stew",
    "soups": "Soup & Stew",
    "stew": "Soup & Stew",
    "stews": "Soup & Stew",
    "soups & stews": "Soup & Stew",
    "soups and stews": "Soup & Stew",
    "chili": "Soup & Stew",
    "salads": "Salad",
    "bread": "Bread & Baking",
    "breads": "Bread & Baking",
    "baking": "Bread & Baking",
    "baked goods": "Bread & Baking",
    "sauce": "Sauce & Condiment",
    "sauces": "Sauce & Condiment",
    "condiment": "Sauce & Condiment",
    "condiments": "Sauce & Condiment",
    "sauces & condiments": "Sauce & Condiment",
    "sauces and condiments": "Sauce & Condiment",
    "dressing": "Sauce & Condiment",
    "marinade": "Sauce & Condiment",
    "crockpot": "Slow Cooker",
    "crock pot": "Slow Cooker",
    "crock-pot": "Slow Cooker",
    # Regions / cuisines
    "american": "American",
    "southern": "American",
    "new american": "American",
    "us": "American",
    "english": "British",
    "uk": "British",
    "cantonese": "Chinese",
    "sichuan": "Chinese",
    "szechuan": "Chinese",
    "chinese-american": "Chinese",
    "tex-mex": "Mexican",
    "tex mex": "Mexican",
    "italian-american": "Italian",
    "greek": "Mediterranean",
    "middle eastern": "Mediterranean",
}

_SPLIT_RE = re.compile(r"[,;/|]+")


def category_key(name: str) -> str:
    """Case-insensitive canonical lookup key for a category name."""
    return " ".join((name or "").split()).casefold()


def normalize_category_name(
    raw: str, *, apply_aliases: bool = False
) -> str:
    """Clean and canonicalize a single category name.

    Matches curated default categories case-insensitively. When `apply_aliases`
    is True (e.g., mapping schema.org `recipeCategory` / `recipeCuisine`),
    common synonyms like 'Main Course' -> 'Dinner' or 'Sides' -> 'Side Dish'
    are also mapped to curated defaults.
    """
    cleaned = " ".join((raw or "").split()).strip()
    if not cleaned:
        return ""
    if len(cleaned) > MAX_CATEGORY_LENGTH:
        cleaned = cleaned[:MAX_CATEGORY_LENGTH].rstrip()

    key = cleaned.casefold()
    if key in _DEFAULT_BY_KEY:
        return _DEFAULT_BY_KEY[key]
    if apply_aliases and key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    return cleaned


def sort_category_names(names: Iterable[str]) -> list[str]:
    """Sort categories with curated defaults first (in canonical order), then custom A-Z."""
    deduped: dict[str, str] = {}
    for raw in names:
        cleaned = normalize_category_name(raw)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in deduped:
            deduped[key] = cleaned

    return sorted(
        deduped.values(),
        key=lambda n: (
            0 if n.casefold() in _DEFAULT_ORDER else 1,
            _DEFAULT_ORDER.get(n.casefold(), 0),
            n.casefold(),
        ),
    )


def normalize_categories(
    raw_values: Iterable[str],
    *,
    apply_aliases: bool = False,
    limit: int = MAX_CATEGORIES_PER_RECIPE,
) -> list[str]:
    """Normalize, deduplicate (case-insensitively), and sort a sequence of category names."""
    seen: dict[str, str] = {}
    for raw in raw_values:
        if not isinstance(raw, str):
            continue
        cleaned = normalize_category_name(raw, apply_aliases=apply_aliases)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen[key] = cleaned
            if len(seen) >= limit:
                break
    return sort_category_names(seen.values())


def suggest_categories_from_metadata(
    raw_category: str = "",
    raw_cuisine: str = "",
) -> list[str]:
    """Extract curated category suggestions from recipe-scrapers category/cuisine strings.

    Only returns recognized curated categories (or aliases mapped to them) so noisy
    blog tags like 'Weeknight Ideas' or '5-Star' don't pollute imported recipes.
    """
    tokens: list[str] = []
    for raw_field in (raw_category, raw_cuisine):
        if not raw_field:
            continue
        for part in _SPLIT_RE.split(str(raw_field)):
            cleaned = " ".join(part.split()).strip()
            if cleaned:
                tokens.append(cleaned)

    matched: list[str] = []
    for token in tokens:
        mapped = normalize_category_name(token, apply_aliases=True)
        if mapped and mapped.casefold() in _DEFAULT_BY_KEY:
            matched.append(mapped)

    return sort_category_names(matched)
