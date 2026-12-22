import { useState, type FormEvent } from "react";
import { mergeShoppingLists } from "../api/shoppingLists";
import type { ShoppingList } from "../types/shoppingList";
import ModalSheet from "./ModalSheet";

type Props = {
  currentList: ShoppingList;
  otherLists: ShoppingList[];
  onClose: () => void;
  onMerged: (result: {
    mergedList: ShoppingList;
    sourceListId: number;
    deleteSource: boolean;
  }) => void;
};

export default function MergeShoppingListModal({
  currentList,
  otherLists,
  onClose,
  onMerged,
}: Props) {
  const [selectedOtherId, setSelectedOtherId] = useState<number>(
    () => otherLists[0]?.id ?? 0,
  );
  const [keepMode, setKeepMode] = useState<"current" | "other">("current");
  const [deleteSource, setDeleteSource] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedOther =
    otherLists.find((l) => l.id === selectedOtherId) ?? otherLists[0] ?? null;

  const targetList = keepMode === "current" ? currentList : selectedOther;
  const sourceList = keepMode === "current" ? selectedOther : currentList;

  const handleSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (!targetList || !sourceList) return;

    setSubmitting(true);
    setError(null);
    try {
      const mergedList = await mergeShoppingLists(
        targetList.id,
        sourceList.id,
        deleteSource,
      );
      onMerged({
        mergedList,
        sourceListId: sourceList.id,
        deleteSource,
      });
    } catch (err: unknown) {
      setError(
        err instanceof Error ? err.message : "Failed to merge shopping lists.",
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <ModalSheet
      onClose={onClose}
      closeDisabled={submitting}
      title="Merge Shopping Lists"
      subtitle="Combine items, quantities, and recipe links"
      maxWidthClass="sm:max-w-md"
      onSubmit={handleSubmit}
      footer={
        <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            className="min-h-[44px] w-full rounded-lg border border-stone-300 bg-white px-4 py-2 text-sm font-medium text-stone-700 transition-colors hover:bg-stone-50 disabled:opacity-60 sm:min-h-[40px] sm:w-auto"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={submitting || !targetList || !sourceList}
            className="min-h-[44px] w-full rounded-lg bg-amber-600 px-4 py-2 text-sm font-medium text-white shadow-xs transition-colors hover:bg-amber-700 disabled:opacity-60 sm:min-h-[40px] sm:w-auto"
          >
            {submitting ? "Merging…" : "Merge Lists"}
          </button>
        </div>
      }
    >
      <div className="space-y-5">
        {error && (
          <div className="rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700">
            {error}
          </div>
        )}

        <div>
          <p className="mb-2 text-xs font-semibold tracking-wide text-stone-500 uppercase">
            Merge with
          </p>
          <div className="space-y-1.5" role="radiogroup" aria-label="List to merge with">
            {otherLists.map((list) => {
              const isSelected = selectedOther?.id === list.id;
              const remaining = Math.max(0, list.item_count - list.checked_count);
              return (
                <label
                  key={list.id}
                  className={[
                    "flex min-h-[48px] cursor-pointer items-center justify-between gap-2.5 rounded-xl border px-3.5 py-2.5 transition-colors",
                    isSelected
                      ? "border-amber-400 bg-amber-50/70"
                      : "border-stone-200 bg-white hover:bg-stone-50",
                  ].join(" ")}
                >
                  <span className="flex min-w-0 flex-1 items-center gap-2.5">
                    <input
                      type="radio"
                      name="merge-other-list"
                      checked={isSelected}
                      disabled={submitting}
                      onChange={() => setSelectedOtherId(list.id)}
                      className="h-4 w-4 shrink-0 accent-amber-600"
                    />
                    <span className="min-w-0 truncate text-sm font-medium text-stone-900">
                      {list.name}
                    </span>
                  </span>
                  <span className="shrink-0 rounded-full bg-stone-100 px-2 py-0.5 text-xs font-medium text-stone-600">
                    {remaining}/{list.item_count}
                  </span>
                </label>
              );
            })}
          </div>
        </div>

        {selectedOther && (
          <div>
            <p className="mb-2 text-xs font-semibold tracking-wide text-stone-500 uppercase">
              Keep which list?
            </p>
            <div
              className="grid grid-cols-1 gap-2 sm:grid-cols-2"
              role="radiogroup"
              aria-label="List to keep"
            >
              <label
                className={[
                  "flex min-h-[48px] cursor-pointer items-center gap-2.5 rounded-xl border px-3.5 py-2.5 transition-colors",
                  keepMode === "current"
                    ? "border-amber-400 bg-amber-50/70"
                    : "border-stone-200 bg-white hover:bg-stone-50",
                ].join(" ")}
              >
                <input
                  type="radio"
                  name="merge-keep-list"
                  checked={keepMode === "current"}
                  disabled={submitting}
                  onChange={() => setKeepMode("current")}
                  className="h-4 w-4 shrink-0 accent-amber-600"
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium text-stone-900">
                    {currentList.name}
                  </span>
                  <span className="block text-[11px] font-medium text-amber-800">
                    Current list
                  </span>
                </span>
              </label>

              <label
                className={[
                  "flex min-h-[48px] cursor-pointer items-center gap-2.5 rounded-xl border px-3.5 py-2.5 transition-colors",
                  keepMode === "other"
                    ? "border-amber-400 bg-amber-50/70"
                    : "border-stone-200 bg-white hover:bg-stone-50",
                ].join(" ")}
              >
                <input
                  type="radio"
                  name="merge-keep-list"
                  checked={keepMode === "other"}
                  disabled={submitting}
                  onChange={() => setKeepMode("other")}
                  className="h-4 w-4 shrink-0 accent-amber-600"
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium text-stone-900">
                    {selectedOther.name}
                  </span>
                  <span className="block text-[11px] text-stone-500">
                    Selected list
                  </span>
                </span>
              </label>
            </div>
          </div>
        )}

        {sourceList && targetList && (
          <div className="space-y-3">
            <label className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-xl border border-stone-200 bg-stone-50/70 px-3.5 py-2.5 transition-colors hover:bg-stone-100/70">
              <input
                type="checkbox"
                checked={deleteSource}
                disabled={submitting}
                onChange={(e) => setDeleteSource(e.target.checked)}
                className="h-5 w-5 shrink-0 rounded border-stone-300 accent-amber-600"
              />
              <span className="min-w-0 text-sm break-words text-stone-700">
                Delete{" "}
                <span className="font-semibold text-stone-900">
                  {sourceList.name}
                </span>{" "}
                after merging
              </span>
            </label>

            <p className="text-xs leading-relaxed break-words text-stone-500">
              Items from{" "}
              <span className="font-medium text-stone-700">
                {sourceList.name}
              </span>{" "}
              will merge into{" "}
              <span className="font-medium text-stone-700">
                {targetList.name}
              </span>
              , combining matching ingredients and compatible units.
            </p>
          </div>
        )}
      </div>
    </ModalSheet>
  );
}
