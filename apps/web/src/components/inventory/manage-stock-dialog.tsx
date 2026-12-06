"use client";

import { useEffect, useState, type FormEvent } from "react";
import { useLocale, useTranslations } from "next-intl";
import { Plus, Trash2 } from "lucide-react";
import { ApiError, browserRequest, newIdempotencyKey } from "@/lib/api-client";
import { fieldClass, primaryButton, secondaryButton } from "@/components/ui/pos-form";
import { Card } from "@/components/ui/card";
import { formatQuantity } from "@/lib/format";
import type {
  InventoryValue,
  OpeningStockResult,
  Paginated,
  ProductOut,
  ShopIdentity,
} from "@/types";

type Mode = "opening" | "count";

/** What the dialog shows after a save, from either endpoint. */
interface SaveResult {
  quantity_on_hand: string;
  batches: { batch_id: string; batch_number: string; expiry_date: string; quantity: string }[];
}

interface BatchDraft {
  batch_number: string;
  expiry_date: string;
  manufacture_date: string;
  quantity: string;
  unit_cost: string;
}

/** The subset of a batch row the count form needs. */
interface CountBatch {
  id: string;
  batch_number: string;
  expiry_date: string;
  quantity_on_hand: string;
}

const emptyBatch = (): BatchDraft => ({
  batch_number: "",
  expiry_date: "",
  manufacture_date: "",
  quantity: "",
  unit_cost: "",
});

/** Parse a localized decimal input (Bangla digits tolerated) into a plain string. */
function num(raw: string): string {
  return raw
    .trim()
    .replace(/[০-৯]/g, (d) => String("০১২৩৪৫৬৭৮৯".indexOf(d)))
    .replace(/,/g, "");
}

/**
 * Manage Stock dialog (Phase 4C).
 *
 * Three jobs in one place, matching how a shopkeeper actually works:
 *  - introduce opening stock for a product that has never been stocked
 *    (with per-batch detail for medicines),
 *  - correct the physical count after a shelf check,
 *  - see what the API accepted so the number on screen is provably the one
 *    recorded in the ledger.
 *
 * Quantities are always entered in the product's **base unit**; the API rejects
 * fractions of a discrete unit, so no client-side rounding can invent stock.
 */
export function ManageStockDialog({
  product,
  shop,
  onClose,
  onSaved,
}: {
  product: ProductOut;
  shop: ShopIdentity | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const t = useTranslations("manageStock");
  const locale = useLocale();
  const [mode, setMode] = useState<Mode>(
    Number(product.stock_on_hand) > 0 ? "count" : "opening",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<SaveResult | null>(null);
  const [batches, setBatches] = useState<BatchDraft[]>([emptyBatch()]);
  const [countBatches, setCountBatches] = useState<CountBatch[]>([]);
  const [countBatchId, setCountBatchId] = useState("");

  const isMedicine = product.is_medicine;
  const isTracked = product.is_stock_tracked !== false;
  const currency = shop?.currency ?? "BDT";

  // A medicine's stock lives on its batches, so a medicine count must name the
  // batch it reconciled. Refetched on entering count mode: a batch created by
  // the opening that just posted will not have existed at mount.
  useEffect(() => {
    if (!isMedicine || !isTracked || mode !== "count") return;
    let cancelled = false;
    browserRequest<Paginated<CountBatch>>(
      "/api/inventory-ops/inventory/batches?product_id=" + product.id + "&window=all&limit=200",
    )
      .then((page) => {
        if (cancelled) return;
        const rows = page.items.filter((b) => Number(b.quantity_on_hand) > 0);
        setCountBatches(rows);
        setCountBatchId((current) =>
          rows.some((b) => b.id === current) ? current : (rows[0]?.id ?? ""),
        );
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [isMedicine, isTracked, product.id, mode]);

  const activeCountBatch = countBatches.find((b) => b.id === countBatchId);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setResult(null);
    const form = new FormData(event.currentTarget);
    const reason = String(form.get("reason") ?? "").trim();

    if (!isTracked) {
      setError("untracked");
      return;
    }

    let path: string;
    let body: Record<string, unknown>;
    if (mode === "opening") {
      path = "/api/inventory-ops/inventory/opening";
      if (isMedicine) {
        const lines = batches
          .filter((b) => b.quantity.trim() || b.batch_number.trim())
          .map((b) => ({
            batch_number: b.batch_number.trim(),
            expiry_date: b.expiry_date,
            manufacture_date: b.manufacture_date || null,
            quantity: num(b.quantity),
            unit_cost: b.unit_cost.trim() ? num(b.unit_cost) : null,
          }));
        if (lines.length === 0) {
          setError("batches");
          return;
        }
        body = { product_id: product.id, batches: lines, reason };
      } else {
        const quantity = num(String(form.get("quantity") ?? ""));
        if (!quantity) {
          setError("quantity");
          return;
        }
        const unitCost = String(form.get("unit_cost") ?? "").trim();
        body = {
          product_id: product.id,
          quantity,
          unit_cost: unitCost ? num(unitCost) : null,
          reason,
        };
      }
    } else {
      path = "/api/inventory-ops/inventory/counts";
      if (isMedicine && !countBatchId) {
        setError("batch");
        return;
      }
      const counted = num(String(form.get("counted_quantity") ?? ""));
      if (counted === "") {
        setError("quantity");
        return;
      }
      body = {
        product_id: product.id,
        batch_id: isMedicine ? countBatchId : null,
        counted_quantity: counted,
        reason,
      };
    }

    setBusy(true);
    try {
      // `/inventory/opening` returns the batches it touched; `/inventory/counts`
      // returns only the stock value. Branching on the mode keeps each call
      // typed to the endpoint it actually hits.
      const init: RequestInit = {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": newIdempotencyKey(),
        },
        body: JSON.stringify(body),
      };
      if (mode === "opening") {
        const opened = await browserRequest<OpeningStockResult>(path, init);
        setResult({
          quantity_on_hand: opened.quantity_on_hand,
          batches: opened.batches,
        });
      } else {
        const corrected = await browserRequest<InventoryValue>(path, init);
        setResult({ quantity_on_hand: corrected.quantity_on_hand, batches: [] });
      }
      onSaved();
    } catch (err) {
      setError(
        err instanceof ApiError && err.code === "validation_error" ? "invalid" : "unknown",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 p-0 sm:items-center sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-label={t("title")}
    >
      <Card className="max-h-[92vh] w-full max-w-xl overflow-y-auto rounded-b-none sm:rounded-b-lg">
        <div className="mb-3 flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-lg font-bold">{t("title")}</h2>
            <p className="truncate text-sm text-[var(--color-muted-foreground)]">
              {product.name_en} · {product.sku}
            </p>
          </div>
          <button type="button" className={secondaryButton} onClick={onClose}>
            {t("close")}
          </button>
        </div>

        <dl className="mb-3 grid grid-cols-2 gap-2 rounded-lg bg-[var(--color-primary-050)] p-3 text-sm">
          <div>
            <dt className="text-[var(--color-muted-foreground)]">{t("current")}</dt>
            <dd className="font-semibold">
              {formatQuantity(product.stock_on_hand, locale)} {product.unit}
            </dd>
          </div>
          <div>
            <dt className="text-[var(--color-muted-foreground)]">{t("threshold")}</dt>
            <dd className="font-semibold">
              {formatQuantity(product.low_stock_threshold, locale)} {product.unit}
            </dd>
          </div>
        </dl>

        {!isTracked ? (
          <p className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
            {t("untracked")}
          </p>
        ) : (
          <>
            <div className="mb-3 flex gap-1 rounded-lg border border-[var(--color-border)] p-1" role="tablist">
              {(["opening", "count"] as const).map((key) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={mode === key}
                  onClick={() => {
                    setMode(key);
                    setResult(null);
                    setError("");
                  }}
                  className={`min-h-9 flex-1 rounded-md px-3 text-sm font-semibold transition-colors ${
                    mode === key
                      ? "bg-[var(--color-primary)] text-white"
                      : "text-[var(--color-ink)] hover:bg-[var(--color-primary-100)]"
                  }`}
                >
                  {t(`mode.${key}`)}
                </button>
              ))}
            </div>
            <p className="mb-3 text-xs text-[var(--color-muted-foreground)]">
              {t(`modeHint.${mode}`)}
            </p>

            <form onSubmit={submit} className="space-y-3">
              <fieldset disabled={busy} className="space-y-3">
                {mode === "opening" && !isMedicine && (
                  <label className="grid gap-1 text-sm font-medium">
                    <span>
                      {t("quantityIn", { unit: product.unit })}
                    </span>
                    <input
                      name="quantity"
                      inputMode="decimal"
                      required
                      className={fieldClass}
                      placeholder="0"
                    />
                  </label>
                )}

                {mode === "opening" && isMedicine && (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="text-sm font-semibold">{t("batches")}</span>
                      <button
                        type="button"
                        className={secondaryButton}
                        onClick={() => setBatches([...batches, emptyBatch()])}
                      >
                        <Plus size={14} aria-hidden="true" />
                        {t("addBatch")}
                      </button>
                    </div>
                    {batches.map((batch, index) => (
                      <div
                        key={index}
                        className="grid gap-2 rounded-lg border border-[var(--color-border)] p-2 sm:grid-cols-2"
                      >
                        <label className="grid gap-1 text-xs font-medium">
                          <span>{t("batchNumber")}</span>
                          <input
                            name="batch_number"
                            value={batch.batch_number}
                            onChange={(e) =>
                              setBatches((prev) =>
                                prev.map((b, i) =>
                                  i === index ? { ...b, batch_number: e.target.value } : b,
                                ),
                              )
                            }
                            className={fieldClass}
                            maxLength={64}
                          />
                        </label>
                        <label className="grid gap-1 text-xs font-medium">
                          <span>{t("expiry")}</span>
                          <input
                            name="expiry_date"
                            type="date"
                            value={batch.expiry_date}
                            onChange={(e) =>
                              setBatches((prev) =>
                                prev.map((b, i) =>
                                  i === index ? { ...b, expiry_date: e.target.value } : b,
                                ),
                              )
                            }
                            className={fieldClass}
                          />
                        </label>
                        <label className="grid gap-1 text-xs font-medium">
                          <span>{t("manufacture")}</span>
                          <input
                            name="manufacture_date"
                            type="date"
                            value={batch.manufacture_date}
                            onChange={(e) =>
                              setBatches((prev) =>
                                prev.map((b, i) =>
                                  i === index ? { ...b, manufacture_date: e.target.value } : b,
                                ),
                              )
                            }
                            className={fieldClass}
                          />
                        </label>
                        <label className="grid gap-1 text-xs font-medium">
                          <span>{t("quantityIn", { unit: product.unit })}</span>
                          <input
                            name="quantity"
                            value={batch.quantity}
                            onChange={(e) =>
                              setBatches((prev) =>
                                prev.map((b, i) =>
                                  i === index ? { ...b, quantity: e.target.value } : b,
                                ),
                              )
                            }
                            inputMode="decimal"
                            className={fieldClass}
                          />
                        </label>
                        <label className="grid gap-1 text-xs font-medium">
                          <span>{t("unitCost", { currency })}</span>
                          <input
                            name="unit_cost"
                            value={batch.unit_cost}
                            onChange={(e) =>
                              setBatches((prev) =>
                                prev.map((b, i) =>
                                  i === index ? { ...b, unit_cost: e.target.value } : b,
                                ),
                              )
                            }
                            inputMode="decimal"
                            className={fieldClass}
                          />
                        </label>
                        {batches.length > 1 && (
                          <button
                            type="button"
                            className="flex items-center gap-1 self-end text-sm text-red-700"
                            onClick={() =>
                              setBatches((prev) => prev.filter((_, i) => i !== index))
                            }
                          >
                            <Trash2 size={14} aria-hidden="true" />
                            {t("removeBatch")}
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}

                {mode === "opening" && !isMedicine && (
                  <label className="grid gap-1 text-sm font-medium">
                    <span>{t("unitCost", { currency })}</span>
                    <input name="unit_cost" inputMode="decimal" className={fieldClass} />
                    <span className="text-xs font-normal text-[var(--color-muted-foreground)]">
                      {t("costHint")}
                    </span>
                  </label>
                )}

                {mode === "count" && isMedicine && (
                  <label className="grid gap-1 text-sm font-medium">
                    <span>{t("batch")}</span>
                    <select
                      value={countBatchId}
                      onChange={(e) => setCountBatchId(e.target.value)}
                      className={fieldClass}
                    >
                      {countBatches.length === 0 && (
                        <option value="">{t("noBatches")}</option>
                      )}
                      {countBatches.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.batch_number} · {t("expiry")} {b.expiry_date} ·{" "}
                          {formatQuantity(b.quantity_on_hand, locale)}
                        </option>
                      ))}
                    </select>
                    <span className="text-xs font-normal text-[var(--color-muted-foreground)]">
                      {t("batchHint")}
                    </span>
                  </label>
                )}

                {mode === "count" && (
                  <label className="grid gap-1 text-sm font-medium">
                    <span>{t("countedIn", { unit: product.unit })}</span>
                    <input
                      key={countBatchId || "product"}
                      name="counted_quantity"
                      inputMode="decimal"
                      required
                      defaultValue={
                        isMedicine
                          ? (activeCountBatch?.quantity_on_hand ?? "")
                          : product.stock_on_hand
                      }
                      className={fieldClass}
                    />
                    <span className="text-xs font-normal text-[var(--color-muted-foreground)]">
                      {t("countHint")}
                    </span>
                  </label>
                )}

                <label className="grid gap-1 text-sm font-medium">
                  <span>{t("reason")}</span>
                  <input
                    name="reason"
                    required
                    minLength={3}
                    maxLength={500}
                    className={fieldClass}
                    placeholder={t("reasonPlaceholder")}
                  />
                </label>
              </fieldset>

              {error && (
                <p role="alert" className="text-sm text-red-700">
                  {t(`errors.${error}` as never)}
                </p>
              )}

              <div className="flex flex-wrap gap-2">
                <button className={primaryButton} disabled={busy}>
                  {busy ? t("saving") : t(mode === "opening" ? "postOpening" : "saveCount")}
                </button>
                <button
                  type="button"
                  className={secondaryButton}
                  disabled={busy}
                  onClick={onClose}
                >
                  {t("cancel")}
                </button>
              </div>
            </form>

            {result && (
              <div className="mt-3 rounded-lg border border-[var(--color-border)] p-3 text-sm">
                <p className="font-semibold text-[var(--color-primary-strong)]">
                  {t("savedTitle")}
                </p>
                <p>
                  {t("newStock")}: {formatQuantity(result.quantity_on_hand, locale)}{" "}
                  {product.unit}
                </p>
                {result.batches.length > 0 && (
                  <ul className="mt-1 space-y-0.5 text-xs text-[var(--color-muted-foreground)]">
                    {result.batches.map((batch) => (
                      <li key={batch.batch_id}>
                        {batch.batch_number} · {t("expiry")} {batch.expiry_date} ·{" "}
                        {formatQuantity(batch.quantity, locale)}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </>
        )}
      </Card>
    </div>
  );
}
