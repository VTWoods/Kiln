import { apiFetch } from "../offline/fetch";
import {
  deleteCachedShoppingList,
  deleteOutboxOpsForList,
  enqueueOutboxOp,
  getCachedRecipe,
  getCachedShoppingList,
  getCachedShoppingLists,
  isOfflineError,
  listOutboxOps,
  OfflineNetworkError,
  saveCachedShoppingList,
  saveCachedShoppingListsSummary,
} from "../offline/store";
import {
  flushOutbox,
  isOfflineCircuitOpen,
  refreshPendingCount,
} from "../offline/sync";
import {
  GROCERY_AISLES,
  type AddShoppingListItemInput,
  type ShoppingList,
  type ShoppingListItem,
} from "../types/shoppingList";

let lastOfflineTempId = 0;

function nextOfflineTempId(): number {
  const candidate = -Date.now();
  lastOfflineTempId =
    lastOfflineTempId === 0
      ? candidate
      : Math.min(lastOfflineTempId - 1, candidate);
  return lastOfflineTempId;
}

async function parseJsonOrThrow<T>(res: Response): Promise<T> {
  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      // Non-JSON response
    }
  }

  if (!res.ok) {
    const errMsg =
      data &&
      typeof data === "object" &&
      "error" in data &&
      typeof (data as { error: unknown }).error === "string"
        ? (data as { error: string }).error
        : `Request failed (HTTP ${res.status})`;
    throw new Error(errMsg);
  }

  return data as T;
}

export async function listShoppingLists(): Promise<ShoppingList[]> {
  try {
    if (!isOfflineCircuitOpen()) {
      const flushed = await flushOutbox();
      if (!flushed) {
        return getCachedShoppingLists();
      }
    }
    const res = await apiFetch("/api/shopping-lists");
    const lists = await parseJsonOrThrow<ShoppingList[]>(res);
    try {
      if ((await listOutboxOps()).length === 0) {
        void saveCachedShoppingListsSummary(lists);
        return lists;
      }
    } catch {
      // If we cannot verify the outbox is empty, keep local cache safe
    }
    return getCachedShoppingLists();
  } catch (err) {
    if (isOfflineError(err)) {
      return getCachedShoppingLists();
    }
    throw err;
  }
}

export async function getShoppingList(id: number): Promise<ShoppingList> {
  if (id < 0) {
    const cached = await getCachedShoppingList(id);
    if (cached) return cached;
    throw new Error(
      "This shopping list has not been synced for offline use yet.",
    );
  }
  try {
    if (!isOfflineCircuitOpen()) {
      const flushed = await flushOutbox();
      if (!flushed) {
        const cached = await getCachedShoppingList(id);
        if (cached) return cached;
        throw new OfflineNetworkError(
          "Pending offline changes have not synced yet.",
        );
      }
    }
    const res = await apiFetch(`/api/shopping-lists/${id}`);
    const list = await parseJsonOrThrow<ShoppingList>(res);
    try {
      if ((await listOutboxOps()).length === 0) {
        void saveCachedShoppingList(list);
        return list;
      }
    } catch {
      // If we cannot verify the outbox is empty, keep local cache safe
    }
    const cached = await getCachedShoppingList(id);
    return cached ?? list;
  } catch (err) {
    if (isOfflineError(err)) {
      const cached = await getCachedShoppingList(id);
      if (cached) return cached;
      throw new Error(
        "This shopping list has not been synced for offline use yet.",
      );
    }
    throw err;
  }
}

export async function createShoppingList(name: string): Promise<ShoppingList> {
  const trimmed = name.trim();
  if (!trimmed) {
    throw new Error("Shopping list name is required.");
  }
  try {
    const res = await apiFetch("/api/shopping-lists", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: trimmed }),
    });
    const created = await parseJsonOrThrow<ShoppingList>(res);
    void saveCachedShoppingList(created);
    return created;
  } catch (err) {
    if (!isOfflineError(err)) throw err;

    const nowIso = new Date().toISOString();
    const tempId = nextOfflineTempId();
    const created: ShoppingList = {
      id: tempId,
      name: trimmed,
      item_count: 0,
      checked_count: 0,
      items: [],
      aisles: [...GROCERY_AISLES],
      created_at: nowIso,
      updated_at: nowIso,
    };
    await saveCachedShoppingList(created);
    await enqueueOutboxOp({
      kind: "create_list",
      listId: tempId,
      name: trimmed,
      createdAt: nowIso,
    });
    await refreshPendingCount();
    return created;
  }
}

export async function deleteShoppingList(id: number): Promise<void> {
  if (id < 0) {
    await deleteCachedShoppingList(id);
    await deleteOutboxOpsForList(id);
    await refreshPendingCount();
    return;
  }
  try {
    const res = await apiFetch(`/api/shopping-lists/${id}`, {
      method: "DELETE",
    });
    if (!res.ok) {
      await parseJsonOrThrow<never>(res);
    }
    await deleteCachedShoppingList(id);
  } catch (err) {
    if (!isOfflineError(err)) throw err;

    await deleteCachedShoppingList(id);
    await deleteOutboxOpsForList(id);
    await enqueueOutboxOp({
      kind: "delete_list",
      listId: id,
      createdAt: new Date().toISOString(),
    });
    await refreshPendingCount();
  }
}

async function addShoppingListItemsOffline(
  listId: number,
  items: AddShoppingListItemInput[],
): Promise<ShoppingList> {
  const cached = await getCachedShoppingList(listId);
  if (!cached) {
    throw new Error("Cannot add items while offline — list is not cached.");
  }

  // Look up cached recipe titles so recipe chips & "By Recipe" grouping work offline
  const uniqueRecipeIds = [
    ...new Set(
      items
        .map((it) => it.recipe_id)
        .filter((rid): rid is number => typeof rid === "number" && rid > 0),
    ),
  ];
  const recipeTitleById = new Map<number, string>();
  await Promise.all(
    uniqueRecipeIds.map(async (rid) => {
      const recipe = await getCachedRecipe(rid);
      if (recipe?.title) {
        recipeTitleById.set(rid, recipe.title);
      }
    }),
  );

  const added: ShoppingListItem[] = items
    .filter((it) => it.name.trim())
    .map((it) => {
      const recipeTitle = it.recipe_id
        ? recipeTitleById.get(it.recipe_id)
        : undefined;
      return {
        id: nextOfflineTempId(),
        shopping_list_id: listId,
        name: it.name.trim(),
        quantity: it.quantity.trim(),
        unit: it.unit.trim(),
        aisle: it.aisle?.trim() || "Other",
        checked: false,
        ...(it.recipe_id
          ? {
              recipe_id: it.recipe_id,
              ...(recipeTitle
                ? {
                    recipe_title: recipeTitle,
                    recipes: [{ id: it.recipe_id, title: recipeTitle }],
                  }
                : {}),
            }
          : {}),
      };
    });

  const nextItems = [...(cached.items ?? []), ...added];
  const updatedList: ShoppingList = {
    ...cached,
    items: nextItems,
    aisles: cached.aisles ?? [...GROCERY_AISLES],
    item_count: nextItems.length,
    checked_count: nextItems.filter((i) => i.checked).length,
    updated_at: new Date().toISOString(),
  };

  await saveCachedShoppingList(updatedList);
  await enqueueOutboxOp({
    kind: "add_items",
    listId,
    tempItems: added.map((a) => ({ tempId: a.id, name: a.name })),
    items,
    createdAt: new Date().toISOString(),
  });
  await refreshPendingCount();
  return updatedList;
}

export async function addShoppingListItems(
  listId: number,
  items: AddShoppingListItemInput[],
): Promise<ShoppingList> {
  if (listId < 0) {
    return addShoppingListItemsOffline(listId, items);
  }
  try {
    const res = await apiFetch(`/api/shopping-lists/${listId}/items`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items }),
    });
    const updated = await parseJsonOrThrow<ShoppingList>(res);
    void saveCachedShoppingList(updated);
    return updated;
  } catch (err) {
    if (!isOfflineError(err)) throw err;
    return addShoppingListItemsOffline(listId, items);
  }
}

async function updateShoppingListItemOffline(
  listId: number,
  itemId: number,
  patch: Partial<
    Pick<ShoppingListItem, "checked" | "name" | "quantity" | "unit" | "aisle">
  >,
): Promise<ShoppingListItem> {
  const cached = await getCachedShoppingList(listId);
  const existing = cached?.items?.find((it) => it.id === itemId);
  if (!cached || !cached.items || !existing) {
    throw new Error("Item not found in offline cache.");
  }

  const updatedItem: ShoppingListItem = { ...existing, ...patch };
  const nextItems = cached.items.map((it) =>
    it.id === itemId ? updatedItem : it,
  );
  await saveCachedShoppingList({
    ...cached,
    items: nextItems,
    item_count: nextItems.length,
    checked_count: nextItems.filter((i) => i.checked).length,
    updated_at: new Date().toISOString(),
  });
  await enqueueOutboxOp({
    kind: "patch_item",
    listId,
    itemId,
    patch,
    createdAt: new Date().toISOString(),
  });
  await refreshPendingCount();
  return updatedItem;
}

export async function updateShoppingListItem(
  listId: number,
  itemId: number,
  patch: Partial<
    Pick<ShoppingListItem, "checked" | "name" | "quantity" | "unit" | "aisle">
  >,
): Promise<ShoppingListItem> {
  if (listId < 0 || itemId < 0) {
    return updateShoppingListItemOffline(listId, itemId, patch);
  }
  try {
    const res = await apiFetch(
      `/api/shopping-lists/${listId}/items/${itemId}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      },
    );
    const updatedItem = await parseJsonOrThrow<ShoppingListItem>(res);

    // Keep cached list in sync with the updated item
    const cached = await getCachedShoppingList(listId);
    if (cached && cached.items) {
      const nextItems = cached.items.map((it) =>
        it.id === itemId ? updatedItem : it,
      );
      void saveCachedShoppingList({
        ...cached,
        items: nextItems,
        item_count: nextItems.length,
        checked_count: nextItems.filter((i) => i.checked).length,
      });
    }
    return updatedItem;
  } catch (err) {
    if (!isOfflineError(err)) throw err;
    return updateShoppingListItemOffline(listId, itemId, patch);
  }
}

async function deleteShoppingListItemOffline(
  listId: number,
  itemId: number,
): Promise<void> {
  const cached = await getCachedShoppingList(listId);
  if (cached && cached.items) {
    const nextItems = cached.items.filter((it) => it.id !== itemId);
    await saveCachedShoppingList({
      ...cached,
      items: nextItems,
      item_count: nextItems.length,
      checked_count: nextItems.filter((i) => i.checked).length,
      updated_at: new Date().toISOString(),
    });
  }
  await enqueueOutboxOp({
    kind: "delete_item",
    listId,
    itemId,
    createdAt: new Date().toISOString(),
  });
  await refreshPendingCount();
}

export async function deleteShoppingListItem(
  listId: number,
  itemId: number,
): Promise<void> {
  if (listId < 0 || itemId < 0) {
    return deleteShoppingListItemOffline(listId, itemId);
  }
  try {
    const res = await apiFetch(
      `/api/shopping-lists/${listId}/items/${itemId}`,
      {
        method: "DELETE",
      },
    );
    if (!res.ok) {
      await parseJsonOrThrow<never>(res);
    }
    const cached = await getCachedShoppingList(listId);
    if (cached && cached.items) {
      const nextItems = cached.items.filter((it) => it.id !== itemId);
      void saveCachedShoppingList({
        ...cached,
        items: nextItems,
        item_count: nextItems.length,
        checked_count: nextItems.filter((i) => i.checked).length,
      });
    }
  } catch (err) {
    if (!isOfflineError(err)) throw err;
    return deleteShoppingListItemOffline(listId, itemId);
  }
}

async function clearCheckedShoppingListItemsOffline(
  listId: number,
): Promise<ShoppingList> {
  const cached = await getCachedShoppingList(listId);
  if (!cached) {
    throw new Error("List not found in offline cache.");
  }
  const nextItems = (cached.items ?? []).filter((it) => !it.checked);
  const updatedList: ShoppingList = {
    ...cached,
    items: nextItems,
    item_count: nextItems.length,
    checked_count: 0,
    updated_at: new Date().toISOString(),
  };
  await saveCachedShoppingList(updatedList);
  await enqueueOutboxOp({
    kind: "clear_checked",
    listId,
    createdAt: new Date().toISOString(),
  });
  await refreshPendingCount();
  return updatedList;
}

export async function clearCheckedShoppingListItems(
  listId: number,
): Promise<ShoppingList> {
  if (listId < 0) {
    return clearCheckedShoppingListItemsOffline(listId);
  }
  try {
    const res = await apiFetch(`/api/shopping-lists/${listId}/checked`, {
      method: "DELETE",
    });
    const updated = await parseJsonOrThrow<ShoppingList>(res);
    void saveCachedShoppingList(updated);
    return updated;
  } catch (err) {
    if (!isOfflineError(err)) throw err;
    return clearCheckedShoppingListItemsOffline(listId);
  }
}

async function mergeShoppingListsOffline(
  targetListId: number,
  sourceListId: number,
  deleteSource: boolean,
): Promise<ShoppingList> {
  const [cachedTarget, cachedSource] = await Promise.all([
    getCachedShoppingList(targetListId),
    getCachedShoppingList(sourceListId),
  ]);
  if (!cachedTarget || !cachedSource) {
    throw new Error(
      "Cannot merge lists while offline — one of the lists is not cached yet.",
    );
  }

  const copiedItems: ShoppingListItem[] = (cachedSource.items ?? []).map(
    (it) => ({
      ...it,
      id: nextOfflineTempId(),
      shopping_list_id: targetListId,
    }),
  );

  const nextItems = [...(cachedTarget.items ?? []), ...copiedItems];
  const updatedTarget: ShoppingList = {
    ...cachedTarget,
    items: nextItems,
    aisles: cachedTarget.aisles ?? [...GROCERY_AISLES],
    item_count: nextItems.length,
    checked_count: nextItems.filter((i) => i.checked).length,
    updated_at: new Date().toISOString(),
  };

  await saveCachedShoppingList(updatedTarget);
  if (deleteSource) {
    await deleteCachedShoppingList(sourceListId);
  }
  await enqueueOutboxOp({
    kind: "merge_lists",
    listId: targetListId,
    sourceListId,
    deleteSource,
    tempItems: copiedItems.map((it) => ({ tempId: it.id, name: it.name })),
    createdAt: new Date().toISOString(),
  });
  await refreshPendingCount();
  return updatedTarget;
}

export async function mergeShoppingLists(
  targetListId: number,
  sourceListId: number,
  deleteSource = true,
): Promise<ShoppingList> {
  if (targetListId === sourceListId) {
    throw new Error("Cannot merge a shopping list into itself.");
  }
  if (targetListId < 0 || sourceListId < 0) {
    return mergeShoppingListsOffline(targetListId, sourceListId, deleteSource);
  }
  try {
    if (!isOfflineCircuitOpen()) {
      const flushed = await flushOutbox();
      if (!flushed) {
        return mergeShoppingListsOffline(
          targetListId,
          sourceListId,
          deleteSource,
        );
      }
    }
    const res = await apiFetch(`/api/shopping-lists/${targetListId}/merge`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_list_id: sourceListId,
        delete_source: deleteSource,
      }),
    });
    const merged = await parseJsonOrThrow<ShoppingList>(res);
    await saveCachedShoppingList(merged);
    if (deleteSource) {
      await deleteCachedShoppingList(sourceListId);
    }
    return merged;
  } catch (err) {
    if (!isOfflineError(err)) throw err;
    return mergeShoppingListsOffline(targetListId, sourceListId, deleteSource);
  }
}
