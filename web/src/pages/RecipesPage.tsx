import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { getImportDraft, listRecipes } from "../api/recipes";
import AddToMealPlanModal from "../components/AddToMealPlanModal";
import AddToShoppingListModal from "../components/AddToShoppingListModal";
import ImportRecipeModal from "../components/ImportRecipeModal";
import { getCachedRecipes } from "../offline/store";
import { formatDayLabel } from "../types/mealPlan";
import {
  formatHostname,
  formatMinutes,
  getMatchingIngredients,
  isRegionCategory,
  isSafeHttpUrl,
  matchesRecipeSearch,
  sortRecipeCategories,
  type ImportedRecipe,
  type Recipe,
} from "../types/recipe";

const UNCATEGORIZED_FILTER = "__uncategorized__";

function extractSharedUrl(
  shareUrl: string | null,
  shareText: string | null,
  shareTitle?: string | null,
): string | null {
  const candidates = [shareUrl, shareText, shareTitle].filter(
    (v): v is string => Boolean(v && v.trim()),
  );
  for (const raw of candidates) {
    const trimmed = raw.trim();
    if (/^https?:\/\/\S+$/i.test(trimmed)) {
      return trimmed.replace(/[).,;!?]+$/, "");
    }
    const match = trimmed.match(/https?:\/\/\S+/i);
    if (match) {
      return match[0].replace(/[).,;!?]+$/, "");
    }
  }
  return null;
}

export default function RecipesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [recipes, setRecipes] = useState<Recipe[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingDraft, setLoadingDraft] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const legacyCategoryParam = searchParams.get("category")?.trim() || "";
  const selectedMeal =
    searchParams.get("meal")?.trim() ||
    (legacyCategoryParam && !isRegionCategory(legacyCategoryParam)
      ? legacyCategoryParam
      : "");
  const selectedRegion =
    searchParams.get("region")?.trim() ||
    (legacyCategoryParam && isRegionCategory(legacyCategoryParam)
      ? legacyCategoryParam
      : "");
  const [failedImages, setFailedImages] = useState<Set<number>>(
    () => new Set(),
  );
  const [showImportModal, setShowImportModal] = useState(false);
  const [modalInitialStep, setModalInitialStep] = useState<"source" | "manual">(
    "source",
  );
  const [draftPreview, setDraftPreview] = useState<ImportedRecipe | null>(null);
  const [sharedImportUrl, setSharedImportUrl] = useState<string | null>(null);
  const [recipeForList, setRecipeForList] = useState<Recipe | null>(null);
  const [recipeForPlan, setRecipeForPlan] = useState<Recipe | null>(null);
  const [addedNotice, setAddedNotice] = useState<{
    listId: number;
    listName: string;
    addedCount: number;
    recipeTitle: string;
  } | null>(null);
  const [plannedNotice, setPlannedNotice] = useState<{
    weekStart: string;
    date: string;
    recipeTitle: string;
  } | null>(null);

  useEffect(() => {
    let active = true;
    let networkSettled = false;
    setError(null);

    // Hydrate immediately from IndexedDB so switching tabs offline never flashes empty
    void getCachedRecipes()
      .then((cached) => {
        if (!active || networkSettled) return;
        if (cached.length > 0) {
          setRecipes(cached);
          setLoading(false);
        }
      })
      .catch(() => {});

    listRecipes()
      .then((data) => {
        if (!active) return;
        networkSettled = true;
        setRecipes(data);
      })
      .catch((err: unknown) => {
        if (!active) return;
        networkSettled = true;
        setError(
          err instanceof Error ? err.message : "Failed to load recipes.",
        );
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const draftToken = searchParams.get("import_draft");
    const importError = searchParams.get("import_error");
    const shareUrl = searchParams.get("share_url");
    const shareText = searchParams.get("share_text");
    const shareTitle = searchParams.get("share_title");
    const hasShare = Boolean(shareUrl || shareText || shareTitle);

    if (!draftToken && !importError && !hasShare) return;

    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete("import_draft");
    nextParams.delete("import_error");
    nextParams.delete("share_url");
    nextParams.delete("share_text");
    nextParams.delete("share_title");
    setSearchParams(nextParams, { replace: true });

    if (importError) {
      setError(importError);
      return;
    }

    if (draftToken) {
      setLoadingDraft(true);
      getImportDraft(draftToken)
        .then((preview) => {
          setSharedImportUrl(null);
          setDraftPreview(preview);
          setShowImportModal(true);
        })
        .catch((err: unknown) => {
          setError(
            err instanceof Error
              ? err.message
              : "Failed to load bookmarklet recipe preview.",
          );
        })
        .finally(() => {
          setLoadingDraft(false);
        });
      return;
    }

    if (hasShare) {
      const extracted = extractSharedUrl(shareUrl, shareText, shareTitle);
      if (!extracted) {
        setError("Could not find a recipe URL in the shared link.");
        return;
      }
      setDraftPreview(null);
      setSharedImportUrl(extracted);
      setShowImportModal(true);
    }
  }, [searchParams, setSearchParams]);

  const handleImported = (created: Recipe) => {
    setRecipes((prev) => [created, ...prev]);
    setDraftPreview(null);
    setSharedImportUrl(null);
    setShowImportModal(false);
  };

  const updateCategoryFilters = (next: {
    meal?: string;
    region?: string;
  }) => {
    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete("category");
    const mealVal = next.meal !== undefined ? next.meal : selectedMeal;
    const regionVal = next.region !== undefined ? next.region : selectedRegion;
    if (mealVal) {
      nextParams.set("meal", mealVal);
    } else {
      nextParams.delete("meal");
    }
    if (regionVal) {
      nextParams.set("region", regionVal);
    } else {
      nextParams.delete("region");
    }
    setSearchParams(nextParams, { replace: true });
  };

  const toggleBadgeCategory = (category: string) => {
    if (isRegionCategory(category)) {
      const isActive =
        selectedRegion.toLowerCase() === category.toLowerCase();
      updateCategoryFilters({ region: isActive ? "" : category });
    } else {
      const isActive = selectedMeal.toLowerCase() === category.toLowerCase();
      updateCategoryFilters({ meal: isActive ? "" : category });
    }
  };

  const hasAnyMealCategories = useMemo(
    () =>
      recipes.some(
        (r) =>
          (r.categories ?? []).length === 0 ||
          (r.categories ?? []).some((c) => !isRegionCategory(c)),
      ),
    [recipes],
  );

  const hasAnyRegionCategories = useMemo(
    () =>
      recipes.some((r) => (r.categories ?? []).some((c) => isRegionCategory(c))),
    [recipes],
  );

  const searchMatchedRecipes = useMemo(() => {
    if (!searchQuery.trim()) return recipes;
    return recipes.filter((recipe) => matchesRecipeSearch(recipe, searchQuery));
  }, [recipes, searchQuery]);

  // Cross-filtered ("faceted") counts:
  // - Meal dropdown counts reflect active region + search
  // - Region dropdown counts reflect active meal + search
  const {
    mealOptions,
    regionOptions,
    uncategorizedCount,
    mealPoolCount,
    regionPoolCount,
  } = useMemo(() => {
    const mealPool = selectedRegion
      ? searchMatchedRecipes.filter((r) =>
          (r.categories ?? []).some(
            (c) => c.toLowerCase() === selectedRegion.toLowerCase(),
          ),
        )
      : searchMatchedRecipes;

    const regionPool =
      selectedMeal === UNCATEGORIZED_FILTER
        ? searchMatchedRecipes.filter((r) => (r.categories ?? []).length === 0)
        : selectedMeal
          ? searchMatchedRecipes.filter((r) =>
              (r.categories ?? []).some(
                (c) => c.toLowerCase() === selectedMeal.toLowerCase(),
              ),
            )
          : searchMatchedRecipes;

    const mealCounts = new Map<string, { label: string; count: number }>();
    let uncategorized = 0;
    for (const recipe of mealPool) {
      const cats = recipe.categories ?? [];
      if (cats.length === 0) {
        uncategorized += 1;
        continue;
      }
      const seen = new Set<string>();
      for (const raw of cats) {
        if (isRegionCategory(raw)) continue;
        const key = raw.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        const existing = mealCounts.get(key);
        if (existing) existing.count += 1;
        else mealCounts.set(key, { label: raw, count: 1 });
      }
    }
    if (
      selectedMeal &&
      selectedMeal !== UNCATEGORIZED_FILTER &&
      !mealCounts.has(selectedMeal.toLowerCase())
    ) {
      mealCounts.set(selectedMeal.toLowerCase(), {
        label: selectedMeal,
        count: 0,
      });
    }

    const regionCounts = new Map<string, { label: string; count: number }>();
    for (const recipe of regionPool) {
      const seen = new Set<string>();
      for (const raw of recipe.categories ?? []) {
        if (!isRegionCategory(raw)) continue;
        const key = raw.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        const existing = regionCounts.get(key);
        if (existing) existing.count += 1;
        else regionCounts.set(key, { label: raw, count: 1 });
      }
    }
    if (selectedRegion && !regionCounts.has(selectedRegion.toLowerCase())) {
      regionCounts.set(selectedRegion.toLowerCase(), {
        label: selectedRegion,
        count: 0,
      });
    }

    const meals = sortRecipeCategories(
      [...mealCounts.values()].map((c) => c.label),
    ).map((label) => ({
      label,
      count: mealCounts.get(label.toLowerCase())?.count ?? 0,
    }));

    const regions = sortRecipeCategories(
      [...regionCounts.values()].map((c) => c.label),
    ).map((label) => ({
      label,
      count: regionCounts.get(label.toLowerCase())?.count ?? 0,
    }));

    return {
      mealOptions: meals,
      regionOptions: regions,
      uncategorizedCount: uncategorized,
      mealPoolCount: mealPool.length,
      regionPoolCount: regionPool.length,
    };
  }, [searchMatchedRecipes, selectedMeal, selectedRegion]);

  const activeMealLabel = useMemo(() => {
    if (!selectedMeal) return "";
    if (selectedMeal === UNCATEGORIZED_FILTER) return "Uncategorized";
    const lower = selectedMeal.toLowerCase();
    return (
      mealOptions.find((c) => c.label.toLowerCase() === lower)?.label ??
      selectedMeal
    );
  }, [selectedMeal, mealOptions]);

  const activeRegionLabel = useMemo(() => {
    if (!selectedRegion) return "";
    const lower = selectedRegion.toLowerCase();
    return (
      regionOptions.find((c) => c.label.toLowerCase() === lower)?.label ??
      selectedRegion
    );
  }, [selectedRegion, regionOptions]);

  const filteredRecipes = useMemo(() => {
    let result = searchMatchedRecipes;
    if (selectedMeal === UNCATEGORIZED_FILTER) {
      result = result.filter((r) => (r.categories ?? []).length === 0);
    } else if (selectedMeal) {
      const targetKey = selectedMeal.toLowerCase();
      result = result.filter((r) =>
        (r.categories ?? []).some((c) => c.toLowerCase() === targetKey),
      );
    }
    if (selectedRegion) {
      const targetKey = selectedRegion.toLowerCase();
      result = result.filter((r) =>
        (r.categories ?? []).some((c) => c.toLowerCase() === targetKey),
      );
    }
    return result;
  }, [searchMatchedRecipes, selectedMeal, selectedRegion]);

  const trimmedQuery = searchQuery.trim();
  const hasCategoryFilter = Boolean(selectedMeal || selectedRegion);
  const hasAnyCategories = hasAnyMealCategories || hasAnyRegionCategories;

  return (
    <section className="space-y-4 sm:space-y-6">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold tracking-tight text-stone-900 sm:text-2xl">
            Recipes
          </h1>
          <p className="mt-1 hidden text-sm text-stone-600 sm:block">
            Store, organize, and browse your personal recipe collection.
          </p>
        </div>

        <button
          type="button"
          onClick={() => {
            setModalInitialStep("source");
            setShowImportModal(true);
          }}
          className="inline-flex min-h-10 shrink-0 items-center gap-1.5 rounded-lg bg-amber-600 px-3.5 py-2 text-sm font-medium text-white shadow-xs transition-colors hover:bg-amber-700 sm:px-4"
        >
          <span className="sm:hidden">+ Add</span>
          <span className="hidden sm:inline">+ Add Recipe</span>
        </button>
      </div>

      {recipes.length > 0 && (
        <div className="space-y-2">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            <div className="relative min-w-0 flex-1">
              <input
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search by title, ingredient, category, or site…"
                aria-label="Filter recipes"
                className="w-full appearance-none rounded-xl border border-stone-200 bg-white py-2.5 pr-11 pl-3.5 text-base text-stone-900 shadow-2xs placeholder:text-stone-400 focus:border-amber-500 focus:ring-2 focus:ring-amber-200 focus:outline-none sm:py-2 sm:text-sm [&::-webkit-search-cancel-button]:hidden"
              />
              {searchQuery && (
                <button
                  type="button"
                  onClick={() => setSearchQuery("")}
                  aria-label="Clear search"
                  className="absolute top-1/2 right-1 inline-flex h-9 w-9 -translate-y-1/2 items-center justify-center rounded-lg text-stone-400 transition-colors hover:bg-stone-100 hover:text-stone-700"
                >
                  ✕
                </button>
              )}
            </div>

            {hasAnyCategories && (
              <div className="grid grid-cols-2 gap-2 sm:flex sm:shrink-0 sm:items-center">
                {hasAnyMealCategories && (
                  <select
                    value={
                      activeMealLabel
                        ? selectedMeal === UNCATEGORIZED_FILTER
                          ? UNCATEGORIZED_FILTER
                          : activeMealLabel
                        : ""
                    }
                    onChange={(e) =>
                      updateCategoryFilters({ meal: e.target.value })
                    }
                    disabled={
                      mealOptions.length === 0 &&
                      uncategorizedCount === 0 &&
                      !selectedMeal
                    }
                    aria-label="Filter by meal or dish"
                    className={[
                      "min-h-11 min-w-0 w-full cursor-pointer rounded-xl border px-3 py-2 text-base shadow-2xs transition-colors focus:border-amber-500 focus:ring-2 focus:ring-amber-200 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50 sm:min-h-[38px] sm:w-44 sm:py-2 sm:text-sm",
                      selectedMeal
                        ? "border-amber-400 bg-amber-50/70 font-medium text-amber-900"
                        : "border-stone-200 bg-white text-stone-700 hover:border-stone-300",
                    ].join(" ")}
                  >
                    <option value="">
                      {selectedRegion || trimmedQuery
                        ? `All meals (${mealPoolCount})`
                        : "All meals"}
                    </option>
                    {mealOptions.map((opt) => (
                      <option key={opt.label} value={opt.label}>
                        {opt.label} ({opt.count})
                      </option>
                    ))}
                    {(uncategorizedCount > 0 ||
                      selectedMeal === UNCATEGORIZED_FILTER) && (
                      <option value={UNCATEGORIZED_FILTER}>
                        Uncategorized ({uncategorizedCount})
                      </option>
                    )}
                  </select>
                )}

                {hasAnyRegionCategories && (
                  <select
                    value={activeRegionLabel}
                    onChange={(e) =>
                      updateCategoryFilters({ region: e.target.value })
                    }
                    disabled={regionOptions.length === 0 && !selectedRegion}
                    aria-label="Filter by region or cuisine"
                    className={[
                      "min-h-11 min-w-0 w-full cursor-pointer rounded-xl border px-3 py-2 text-base shadow-2xs transition-colors focus:border-amber-500 focus:ring-2 focus:ring-amber-200 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50 sm:min-h-[38px] sm:w-44 sm:py-2 sm:text-sm",
                      selectedRegion
                        ? "border-amber-400 bg-amber-50/70 font-medium text-amber-900"
                        : "border-stone-200 bg-white text-stone-700 hover:border-stone-300",
                    ].join(" ")}
                  >
                    <option value="">
                      {selectedMeal || trimmedQuery
                        ? `All regions (${regionPoolCount})`
                        : "All regions"}
                    </option>
                    {regionOptions.map((opt) => (
                      <option key={opt.label} value={opt.label}>
                        {opt.label} ({opt.count})
                      </option>
                    ))}
                  </select>
                )}
              </div>
            )}
          </div>

          {(hasCategoryFilter || trimmedQuery) && (
            <div className="flex flex-wrap items-center justify-between gap-2 px-0.5 text-xs text-stone-500">
              <span>
                Showing{" "}
                <strong className="font-medium text-stone-800">
                  {filteredRecipes.length}
                </strong>{" "}
                of {recipes.length} recipe{recipes.length === 1 ? "" : "s"}
              </span>
              {hasCategoryFilter && (
                <button
                  type="button"
                  onClick={() => updateCategoryFilters({ meal: "", region: "" })}
                  className="rounded-md px-1.5 py-0.5 font-medium text-amber-700 hover:bg-amber-50 hover:text-amber-800"
                >
                  Clear filters
                </button>
              )}
            </div>
          )}
        </div>
      )}

      {loadingDraft && (
        <div
          role="status"
          className="flex items-center gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900"
        >
          <span className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-amber-600 border-t-transparent" />
          <span>Loading recipe preview…</span>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="flex items-center justify-between gap-3 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-700"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-red-600 transition-colors hover:bg-red-100 hover:text-red-900"
            aria-label="Dismiss error"
          >
            ✕
          </button>
        </div>
      )}

      {addedNotice && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-800">
          <span className="min-w-0">
            Added <strong>{addedNotice.addedCount}</strong> ingredient
            {addedNotice.addedCount === 1 ? "" : "s"} from{" "}
            <strong>{addedNotice.recipeTitle}</strong> to{" "}
            <strong>{addedNotice.listName}</strong>.
          </span>
          <div className="flex items-center gap-2">
            <Link
              to={`/shopping-lists?list=${addedNotice.listId}`}
              className="py-1 font-medium text-emerald-900 underline hover:text-emerald-700"
            >
              View Shopping List →
            </Link>
            <button
              type="button"
              onClick={() => setAddedNotice(null)}
              className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-emerald-700 transition-colors hover:bg-emerald-100 hover:text-emerald-900"
              aria-label="Dismiss"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      {plannedNotice && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-800">
          <span className="min-w-0">
            Added <strong>{plannedNotice.recipeTitle}</strong> to your meal plan
            for{" "}
            <strong>
              {formatDayLabel(plannedNotice.date).weekday},{" "}
              {formatDayLabel(plannedNotice.date).shortDate}
            </strong>
            .
          </span>
          <div className="flex items-center gap-2">
            <Link
              to={`/meal-plan?week=${plannedNotice.weekStart}`}
              className="py-1 font-medium text-emerald-900 underline hover:text-emerald-700"
            >
              View Meal Plan →
            </Link>
            <button
              type="button"
              onClick={() => setPlannedNotice(null)}
              className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-emerald-700 transition-colors hover:bg-emerald-100 hover:text-emerald-900"
              aria-label="Dismiss"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      {loading ? (
        <div className="grid gap-3 sm:grid-cols-2 sm:gap-5 lg:grid-cols-3">
          {[0, 1, 2].map((n) => (
            <div
              key={n}
              className="h-28 animate-pulse rounded-2xl border border-stone-200 bg-white sm:h-64"
            />
          ))}
        </div>
      ) : recipes.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-stone-300 bg-white p-6 text-center sm:p-10">
          <p className="text-base font-medium text-stone-800">No recipes yet</p>
          <p className="mt-1 text-sm text-stone-500">
            Import a recipe from a website or enter your own from scratch.
          </p>
          <div className="mt-4 flex flex-wrap justify-center gap-2">
            <button
              type="button"
              onClick={() => {
                setModalInitialStep("source");
                setShowImportModal(true);
              }}
              className="inline-flex min-h-10 items-center gap-2 rounded-lg bg-amber-600 px-4 py-2 text-sm font-medium text-white shadow-xs hover:bg-amber-700"
            >
              Import from URL
            </button>
            <button
              type="button"
              onClick={() => {
                setModalInitialStep("manual");
                setShowImportModal(true);
              }}
              className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-stone-300 bg-white px-4 py-2 text-sm font-medium text-stone-700 hover:bg-stone-50"
            >
              Add Manually
            </button>
          </div>
        </div>
      ) : filteredRecipes.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-stone-300 bg-white p-8 text-center">
          <p className="text-base font-medium text-stone-800">
            {(() => {
              const filterSummary = [activeRegionLabel, activeMealLabel]
                .filter(Boolean)
                .join(" · ");
              if (trimmedQuery && filterSummary) {
                return `No ${filterSummary} recipes match "${trimmedQuery}"`;
              }
              if (filterSummary) {
                return `No ${filterSummary} recipes found`;
              }
              return `No recipes match "${trimmedQuery}"`;
            })()}
          </p>
          <div className="mt-3 flex flex-wrap justify-center gap-2">
            {trimmedQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                className="inline-flex min-h-10 items-center rounded-lg border border-stone-300 bg-white px-4 py-2 text-sm font-medium text-stone-700 hover:bg-stone-50"
              >
                Clear search
              </button>
            )}
            {hasCategoryFilter && (
              <button
                type="button"
                onClick={() => updateCategoryFilters({ meal: "", region: "" })}
                className="inline-flex min-h-10 items-center rounded-lg border border-stone-300 bg-white px-4 py-2 text-sm font-medium text-stone-700 hover:bg-stone-50"
              >
                Reset filters
              </button>
            )}
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 sm:gap-5 lg:grid-cols-3">
          {filteredRecipes.map((recipe) => {
            const totalMinutes = recipe.prep_minutes + recipe.cook_minutes;
            const hasSource = isSafeHttpUrl(recipe.source_url);
            const showImage =
              Boolean(recipe.image_url) && !failedImages.has(recipe.id);
            const matchedIngredients = trimmedQuery
              ? getMatchingIngredients(recipe, trimmedQuery)
              : [];

            return (
              <div
                key={recipe.id}
                className="group flex flex-row overflow-hidden rounded-2xl border border-stone-200 bg-white shadow-xs transition-shadow hover:shadow-md sm:flex-col"
              >
                <Link
                  to={`/recipes/${recipe.id}`}
                  className="block w-24 shrink-0 overflow-hidden bg-stone-100 sm:aspect-16/10 sm:w-full"
                >
                  {showImage ? (
                    <img
                      src={recipe.image_url}
                      alt={recipe.title}
                      loading="lazy"
                      decoding="async"
                      onError={() =>
                        setFailedImages((prev) => {
                          if (prev.has(recipe.id)) return prev;
                          const next = new Set(prev);
                          next.add(recipe.id);
                          return next;
                        })
                      }
                      className="h-full w-full object-cover transition-transform duration-300 group-hover:scale-103"
                    />
                  ) : (
                    <div className="flex h-full w-full items-center justify-center bg-amber-50/70 px-2 text-center text-xs font-medium text-amber-800/70">
                      No photo
                    </div>
                  )}
                </Link>

                <div className="flex min-w-0 flex-1 flex-col p-3 sm:p-4">
                  <Link
                    to={`/recipes/${recipe.id}`}
                    className="line-clamp-2 text-sm font-semibold leading-snug text-stone-900 group-hover:text-amber-700 sm:text-base"
                  >
                    {recipe.title}
                  </Link>

                  {recipe.categories && recipe.categories.length > 0 && (
                    <div className="mt-1.5 flex min-w-0 flex-wrap gap-1">
                      {recipe.categories.map((cat) => {
                        const isActive = isRegionCategory(cat)
                          ? selectedRegion.toLowerCase() === cat.toLowerCase()
                          : selectedMeal.toLowerCase() === cat.toLowerCase();
                        return (
                          <button
                            key={cat}
                            type="button"
                            onClick={() => toggleBadgeCategory(cat)}
                            className={[
                              "max-w-full truncate rounded-full px-2 py-0.5 text-[11px] font-medium transition-colors",
                              isActive
                                ? "bg-amber-600 text-white"
                                : "bg-amber-50 text-amber-800 ring-1 ring-amber-200/70 hover:bg-amber-100",
                            ].join(" ")}
                          >
                            {cat}
                          </button>
                        );
                      })}
                    </div>
                  )}

                  {recipe.description && (
                    <div className="hidden sm:block">
                      <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-stone-500">
                        {recipe.description}
                      </p>
                    </div>
                  )}

                  {matchedIngredients.length > 0 && (
                    <p className="mt-1 truncate text-[11px] font-medium text-amber-800/85">
                      Matches: {matchedIngredients.slice(0, 3).join(", ")}
                      {matchedIngredients.length > 3 ? "…" : ""}
                    </p>
                  )}

                  <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-xs text-stone-500 sm:mt-auto sm:pt-4">
                    <div className="flex flex-wrap items-center gap-1.5 sm:gap-2">
                      <span>
                        {recipe.ingredient_count} ingredient
                        {recipe.ingredient_count === 1 ? "" : "s"}
                      </span>
                      {totalMinutes > 0 && (
                        <>
                          <span>•</span>
                          <span>{formatMinutes(totalMinutes)}</span>
                        </>
                      )}
                    </div>

                    {hasSource && (
                      <a
                        href={recipe.source_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        title={`Open original recipe on ${formatHostname(recipe.source_url)}`}
                        className="inline-block max-w-[150px] truncate py-0.5 font-medium text-amber-700 hover:text-amber-800 hover:underline"
                      >
                        {formatHostname(recipe.source_url)} ↗
                      </a>
                    )}
                  </div>

                  <div className="mt-2 grid grid-cols-2 gap-2 border-t border-stone-100 pt-2 sm:mt-3 sm:pt-3">
                    <button
                      type="button"
                      onClick={() => setRecipeForPlan(recipe)}
                      title="Add to Meal Plan"
                      className="min-h-10 rounded-lg border border-stone-200 bg-stone-50 px-2.5 py-2 text-xs font-medium text-stone-700 transition-colors hover:border-amber-300 hover:bg-amber-50 hover:text-amber-900"
                    >
                      + Plan
                    </button>
                    <button
                      type="button"
                      onClick={() => setRecipeForList(recipe)}
                      title="Add to Shopping List"
                      className="min-h-10 rounded-lg border border-stone-200 bg-stone-50 px-2.5 py-2 text-xs font-medium text-stone-700 transition-colors hover:border-amber-300 hover:bg-amber-50 hover:text-amber-900"
                    >
                      + List
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {showImportModal && (
        <ImportRecipeModal
          initialPreview={draftPreview}
          initialUrl={sharedImportUrl ?? undefined}
          autoFetch={Boolean(sharedImportUrl)}
          initialStep={modalInitialStep}
          onClose={() => {
            setDraftPreview(null);
            setSharedImportUrl(null);
            setModalInitialStep("source");
            setShowImportModal(false);
          }}
          onSaved={(created) => {
            setModalInitialStep("source");
            handleImported(created);
          }}
        />
      )}

      {recipeForList && (
        <AddToShoppingListModal
          recipeId={recipeForList.id}
          recipeTitle={recipeForList.title}
          onClose={() => setRecipeForList(null)}
          onAdded={(info) => {
            setAddedNotice({
              ...info,
              recipeTitle: recipeForList.title,
            });
            setRecipeForList(null);
          }}
        />
      )}

      {recipeForPlan && (
        <AddToMealPlanModal
          recipeId={recipeForPlan.id}
          recipeTitle={recipeForPlan.title}
          onClose={() => setRecipeForPlan(null)}
          onAdded={(info) => {
            setPlannedNotice(info);
            setRecipeForPlan(null);
          }}
        />
      )}
    </section>
  );
}
