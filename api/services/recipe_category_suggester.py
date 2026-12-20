"""Automatic recipe category & region lookup service (swappable ABC + Gemini + local heuristics)."""

from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .recipe_categories import (
    DEFAULT_MEAL_CATEGORIES,
    DEFAULT_RECIPE_CATEGORIES,
    DEFAULT_REGION_CATEGORIES,
    normalize_categories,
    sort_category_names,
)

logger = logging.getLogger(__name__)

DEFAULT_CATEGORY_SUGGEST_MODEL = "gemini-3.5-flash-lite"
CATEGORY_SUGGEST_TIMEOUT_SECONDS = 12.0

CATEGORY_SUGGESTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "categories": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "1 to 3 concise categories for the recipe: meal/dish type(s) "
                "(e.g. Dinner, Breakfast, Side Dish, Pasta, Dessert, Bread & Baking, "
                "Sauce & Condiment, Soup & Stew, Salad, Slow Cooker) plus a region/cuisine "
                "(e.g. Italian, Mexican, Chinese, Korean, American, British, Cuban, Polish, "
                "French, Japanese, Thai, Indian, Mediterranean) if clearly applicable."
            ),
        },
    },
    "required": ["categories"],
}


@dataclass(frozen=True)
class CategorySuggestionResult:
    categories: list[str]
    source: str  # "gemini" or "heuristic"
    model_used: str = ""


class RecipeCategorySuggester(ABC):
    """Provider-agnostic interface for suggesting meal/dish and region categories for a recipe."""

    @abstractmethod
    def suggest(
        self,
        *,
        title: str,
        description: str = "",
        ingredients: Iterable[str] = (),
        source_url: str = "",
        existing_categories: Iterable[str] = (),
        available_categories: Iterable[str] = (),
    ) -> CategorySuggestionResult:
        raise NotImplementedError


# Ordered keyword patterns for offline / fallback heuristic categorization.
# Each tuple is (category_name, compiled_regex_list).
def _compile_words(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(rf"\b(?:{p})\b", re.IGNORECASE) for p in patterns)


_MEAL_HEURISTIC_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "Breakfast",
        _compile_words(
            r"breakfast",
            r"brunch",
            r"pancakes?",
            r"waffles?",
            r"french toast",
            r"omelet(?:te)?s?",
            r"frittatas?",
            r"sausage and biscuits?",
            r"biscuits? and gravy",
            r"hash\s*browns?",
            r"oatmeal",
            r"granola",
            r"quiche",
            r"eggs? benedict",
            r"cinnamon rolls?",
            r"bubble bread",
            r"monkey bread",
        ),
    ),
    (
        "Dessert",
        _compile_words(
            r"dessert",
            r"cookies?",
            r"biscotti",
            r"brownies?",
            r"cupcakes?",
            r"cheesecakes?",
            r"apple crisp",
            r"fruit crisp",
            r"cobblers?",
            r"crumbles?",
            r"tiramisu",
            r"(?<!yorkshire\s)puddings?(?!\s+mix)",
            r"ice cream",
            r"sorbet",
            r"fudge",
            r"tarts?",
            r"(?<!shepherd's\s)(?<!pot\s)pies?(?!\s+crust)",
            r"(?<!rice\s)(?<!crab\s)(?<!fish\s)cakes?(?!\s+flour)",
        ),
    ),
    (
        "Bread & Baking",
        _compile_words(
            r"artisan bread",
            r"sourdough",
            r"focaccia",
            r"brioche",
            r"baguettes?",
            r"ciabatta",
            r"dinner rolls?",
            r"yorkshire pudding",
            r"biscotti",
            r"scones?",
            r"muffins?",
            r"banana bread",
            r"cornbread",
            r"naan",
            r"pita bread",
            r"bubble bread",
            r"yeast bread",
        ),
    ),
    (
        "Sauce & Condiment",
        _compile_words(
            r"horseradish sauce",
            r"soy sauce$",
            r"hot sauce",
            r"barbecue sauce",
            r"bbq sauce",
            r"marinara sauce",
            r"alfredo sauce",
            r"pesto",
            r"chimichurri",
            r"salsa verde$",
            r"guacamole",
            r"aioli",
            r"vinaigrette",
            r"salad dressing",
            r"gravy",
            r"marinade",
            r"dip$",
            r"relish",
            r"chutney",
            r"condiment",
        ),
    ),
    (
        "Soup & Stew",
        _compile_words(
            r"soup",
            r"stew",
            r"chili",
            r"chowder",
            r"bisque",
            r"gumbo",
            r"pozole",
            r"pho",
            r"ramen",
            r"minestrone",
        ),
    ),
    (
        "Salad",
        _compile_words(
            r"salad",
            r"coleslaw",
            r"slaw",
            r"caprese",
            r"tabbouleh",
        ),
    ),
    (
        "Pasta",
        _compile_words(
            r"pasta",
            r"spaghetti",
            r"fettuccine",
            r"linguine",
            r"penne",
            r"rigatoni",
            r"fusilli",
            r"farfalle",
            r"ziti",
            r"lasagna",
            r"mac and cheese",
            r"macaroni",
            r"ravioli",
            r"gnocchi",
            r"tortellini",
            r"carbonara",
            r"bolognese",
            r"orzo",
        ),
    ),
    (
        "Slow Cooker",
        _compile_words(
            r"slow[\s-]?cooker",
            r"crock[\s-]?pot",
        ),
    ),
    (
        "Side Dish",
        _compile_words(
            r"side dish",
            r"mashed potatoes?",
            r"baked potatoes?",
            r"potato gratin",
            r"roasted parsnips?",
            r"roasted vegetables?",
            r"roasted carrots?",
            r"roasted broccoli",
            r"brussels sprouts?",
            r"green beans?",
            r"stuffing",
            r"dressing",
            r"yorkshire pudding",
            r"corn salad",
            r"mac and cheese",
            r"garlic bread",
            r"rice pilaf",
        ),
    ),
    (
        "Appetizer",
        _compile_words(
            r"appetizer",
            r"starter",
            r"bruschetta",
            r"crostini",
            r"deviled eggs?",
            r"nachos",
            r"jalapeno poppers?",
            r"spring rolls?",
            r"egg rolls?",
            r"wings?",
        ),
    ),
)

_REGION_HEURISTIC_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "Mexican",
        _compile_words(
            r"mexican",
            r"tacos?",
            r"carnitas",
            r"enchiladas?",
            r"quesadillas?",
            r"burritos?",
            r"fajitas?",
            r"crunchwrap",
            r"chorizo",
            r"elote",
            r"esquites",
            r"salsa verde",
            r"pozole",
            r"tamales?",
            r"chilaquiles",
            r"tex[\s-]?mex",
            r"guacamole",
        ),
    ),
    (
        "Italian",
        _compile_words(
            r"italian",
            r"tuscan",
            r"ziti",
            r"lasagna",
            r"risotto",
            r"gnocchi",
            r"carbonara",
            r"bolognese",
            r"marinara",
            r"parmigiana",
            r"marsala",
            r"piccata",
            r"biscotti",
            r"tiramisu",
            r"focaccia",
            r"ciabatta",
            r"minestrone",
            r"pancetta",
            r"marry me chicken",
        ),
    ),
    (
        "Chinese",
        _compile_words(
            r"chinese",
            r"chungking",
            r"sichuan",
            r"szechuan",
            r"cantonese",
            r"orange chicken",
            r"general tso",
            r"kung pao",
            r"sweet and sour",
            r"beef with broccoli",
            r"beef and broccoli",
            r"pepper steak",
            r"lo mein",
            r"chow mein",
            r"fried rice",
            r"mapo tofu",
            r"dumplings?",
            r"wontons?",
            r"shaoxing",
        ),
    ),
    (
        "Korean",
        _compile_words(
            r"korean",
            r"umma",
            r"tteokbokki",
            r"bulgogi",
            r"bibimbap",
            r"kimchi",
            r"gochujang",
            r"japchae",
            r"galbi",
            r"kalbi",
            r"banchan",
        ),
    ),
    (
        "Japanese",
        _compile_words(
            r"japanese",
            r"teriyaki",
            r"katsu",
            r"ramen",
            r"udon",
            r"soba",
            r"sushi",
            r"tempura",
            r"yakitori",
            r"okonomiyaki",
            r"gyoza",
            r"miso soup",
            r"donburi",
        ),
    ),
    (
        "Thai",
        _compile_words(
            r"thai",
            r"pad thai",
            r"pad see ew",
            r"tom yum",
            r"massaman",
            r"panang",
            r"green curry",
            r"red curry",
        ),
    ),
    (
        "Indian",
        _compile_words(
            r"indian",
            r"tikka masala",
            r"butter chicken",
            r"biryani",
            r"vindaloo",
            r"korma",
            r"palak paneer",
            r"saag",
            r"dal",
            r"chana masala",
            r"samosa",
            r"garam masala",
            r"tandoori",
        ),
    ),
    (
        "French",
        _compile_words(
            r"french",
            r"coq au vin",
            r"boeuf bourguignon",
            r"beef bourguignon",
            r"ratatouille",
            r"cassoulet",
            r"bouillabaisse",
            r"quiche lorraine",
            r"cr[eê]pes?",
            r"brioche",
            r"croissants?",
            r"bechamel",
        ),
    ),
    (
        "Mediterranean",
        _compile_words(
            r"mediterranean",
            r"greek",
            r"gyros?",
            r"souvlaki",
            r"moussaka",
            r"tzatziki",
            r"falafel",
            r"shawarma",
            r"hummus",
            r"shakshuka",
            r"tabbouleh",
            r"spanakopita",
        ),
    ),
    (
        "British",
        _compile_words(
            r"british",
            r"yorkshire pudding",
            r"shepherd's pie",
            r"cottage pie",
            r"fish and chips",
            r"bangers and mash",
            r"beef wellington",
            r"cornish pasty",
            r"scones?",
        ),
    ),
    (
        "Cuban",
        _compile_words(
            r"cuban",
            r"arroz imperial",
            r"ropa vieja",
            r"picadillo",
            r"cubano",
            r"mojo pork",
        ),
    ),
    (
        "Polish",
        _compile_words(
            r"polish",
            r"pierogi(?:es)?",
            r"kielbasa",
            r"bigos",
            r"golabki",
        ),
    ),
    (
        "American",
        _compile_words(
            r"all-american",
            r"american",
            r"meatloaf",
            r"pot roast",
            r"thanksgiving",
            r"southern",
            r"cajun",
            r"creole",
            r"bbq",
            r"barbecue",
            r"pulled pork",
            r"sloppy joes?",
            r"cornbread",
            r"biscuits? and gravy",
        ),
    ),
)

_SAVORY_MAIN_INDICATORS = _compile_words(
    r"chicken",
    r"beef",
    r"pork",
    r"steak",
    r"shrimp",
    r"salmon",
    r"fish",
    r"turkey",
    r"lamb",
    r"sausage",
    r"kielbasa",
    r"meatloaf",
    r"tacos?",
    r"casserole",
    r"stir[\s-]?fry",
    r"roast",
    r"tenderloin",
    r"brisket",
    r"burger",
    r"chili",
    r"stew",
    r"pasta",
    r"ziti",
    r"lasagna",
    r"curry",
)

_NON_DINNER_PRIMARY = frozenset(
    {"Breakfast", "Dessert", "Side Dish", "Sauce & Condiment", "Bread & Baking", "Appetizer"}
)


def suggest_categories_heuristically(
    *,
    title: str,
    description: str = "",
    ingredients: Iterable[str] = (),
    existing_categories: Iterable[str] = (),
) -> list[str]:
    """Offline keyword heuristic for meal/dish and region categories."""
    found = set(normalize_categories(existing_categories, apply_aliases=True))

    title_and_desc = f"{title} {description}".strip()
    full_text = " ".join([title, description, *ingredients]).strip()

    # Check title + description first for meal/dish type (less noisy than ingredients)
    for cat, patterns in _MEAL_HEURISTIC_RULES:
        if any(p.search(title_and_desc) for p in patterns):
            found.add(cat)

    # Check title + description + ingredients for region/cuisine cues
    for cat, patterns in _REGION_HEURISTIC_RULES:
        if any(p.search(full_text) for p in patterns):
            found.add(cat)

    # Default savory mains to Dinner when no conflicting primary course was matched
    has_non_dinner_primary = bool(found & _NON_DINNER_PRIMARY)
    if (
        "Dinner" not in found
        and not has_non_dinner_primary
        and (
            "Pasta" in found
            or "Soup & Stew" in found
            or any(p.search(title_and_desc) for p in _SAVORY_MAIN_INDICATORS)
        )
    ):
        found.add("Dinner")

    return sort_category_names(found)


def _parse_suggested_json(raw_text: str) -> list[str]:
    text = (raw_text or "").strip()
    if not text:
        return []
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    data = json.loads(text)
    if not isinstance(data, dict):
        return []
    raw_cats = data.get("categories")
    if not isinstance(raw_cats, list):
        return []
    return normalize_categories(
        [str(c) for c in raw_cats if isinstance(c, str)],
        apply_aliases=True,
        limit=4,
    )


class HybridRecipeCategorySuggester(RecipeCategorySuggester):
    """Suggests recipe categories using Gemini Interactions API when configured, with local fallback."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = DEFAULT_CATEGORY_SUGGEST_MODEL,
        fallback_model: str = "",
        client: Any = None,
        timeout: float = CATEGORY_SUGGEST_TIMEOUT_SECONDS,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.model = (model or DEFAULT_CATEGORY_SUGGEST_MODEL).strip() or DEFAULT_CATEGORY_SUGGEST_MODEL
        self.fallback_model = (fallback_model or "").strip()
        self._client = client
        self._timeout = timeout

    def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if not self.api_key:
            return None
        try:
            from google import genai
        except ImportError:
            return None
        self._client = genai.Client(
            api_key=self.api_key,
            http_options={"retry_options": {"attempts": 1}},
        )
        return self._client

    def _build_prompt(
        self,
        *,
        title: str,
        description: str,
        ingredients: list[str],
        source_url: str,
        existing_categories: list[str],
        custom_categories: list[str],
    ) -> str:
        lines = [
            "Classify this recipe into 1 to 3 concise categories for a personal cooking app.",
            f"Meal & Dish options: {', '.join(DEFAULT_MEAL_CATEGORIES)}",
            f"Region / Cuisine options: {', '.join(DEFAULT_REGION_CATEGORIES)}",
        ]
        if custom_categories:
            lines.append(f"Existing custom categories: {', '.join(custom_categories)}")
        lines.extend(
            [
                "Rules:",
                "- Pick 1-2 fitting Meal & Dish categories (e.g. Dinner, Breakfast, Side Dish, Pasta, Dessert, Bread & Baking, Sauce & Condiment, Soup & Stew, Salad, Slow Cooker).",
                "- Also include 1 Region / Cuisine category if the dish clearly belongs to one (e.g. Mexican, Italian, Chinese, Korean, American, British, Cuban, Polish, French, Japanese, Thai, Indian, Mediterranean, or another specific cuisine if clearly applicable).",
                "- Do not add a region if the dish is generic with no distinct regional identity (e.g. basic mashed potatoes or roasted parsnips).",
                "- Prefer exact names from the lists above.",
                "",
                f"Title: {title}",
            ]
        )
        if description:
            lines.append(f"Description: {description[:400]}")
        if ingredients:
            lines.append(f"Ingredients: {', '.join(ingredients[:25])}")
        if source_url:
            lines.append(f"Source URL: {source_url[:200]}")
        if existing_categories:
            lines.append(f"Already detected from page metadata: {', '.join(existing_categories)}")
        return "\n".join(lines)

    def suggest(
        self,
        *,
        title: str,
        description: str = "",
        ingredients: Iterable[str] = (),
        source_url: str = "",
        existing_categories: Iterable[str] = (),
        available_categories: Iterable[str] = (),
    ) -> CategorySuggestionResult:
        clean_title = (title or "").strip()
        clean_desc = (description or "").strip()
        clean_ings = [str(i).strip() for i in ingredients if str(i).strip()]
        clean_existing = normalize_categories(existing_categories, apply_aliases=True)

        if not clean_title and not clean_desc and not clean_ings:
            return CategorySuggestionResult(categories=clean_existing, source="heuristic")

        default_keys = {c.casefold() for c in DEFAULT_RECIPE_CATEGORIES}
        custom_cats = [
            c
            for c in sort_category_names(available_categories)
            if c.casefold() not in default_keys
        ]

        client = self._get_client()
        if client is not None:
            prompt = self._build_prompt(
                title=clean_title,
                description=clean_desc,
                ingredients=clean_ings,
                source_url=(source_url or "").strip(),
                existing_categories=clean_existing,
                custom_categories=custom_cats,
            )
            models_to_try = [self.model]
            if self.fallback_model and self.fallback_model != self.model:
                models_to_try.append(self.fallback_model)

            for model_name in models_to_try:
                try:
                    thinking = "minimal" if "flash-lite" in model_name.lower() else "low"
                    response = client.interactions.create(
                        model=model_name,
                        input=prompt,
                        generation_config={"thinking_level": thinking},
                        response_format={
                            "type": "text",
                            "mime_type": "application/json",
                            "schema": CATEGORY_SUGGESTION_SCHEMA,
                        },
                        store=False,
                        timeout=self._timeout,
                    )
                    raw_text = str(getattr(response, "output_text", None) or "")
                    suggested = _parse_suggested_json(raw_text)
                    if suggested:
                        return CategorySuggestionResult(
                            categories=suggested,
                            source="gemini",
                            model_used=model_name,
                        )
                except Exception as exc:
                    logger.warning(
                        "Gemini category lookup on %s failed (%s)",
                        model_name,
                        exc,
                    )

        heuristic = suggest_categories_heuristically(
            title=clean_title,
            description=clean_desc,
            ingredients=clean_ings,
            existing_categories=clean_existing,
        )
        return CategorySuggestionResult(categories=heuristic, source="heuristic")
