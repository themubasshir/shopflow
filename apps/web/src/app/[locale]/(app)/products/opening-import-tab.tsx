"use client";

import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { AlertTriangle, Check, Download, Upload } from "lucide-react";
import { browserRequest, newIdempotencyKey, type ApiError } from "@/lib/api-client";
import { primaryButton, secondaryButton } from "@/components/ui/pos-form";
import { Card } from "@/components/ui/card";
import { formatQuantity } from "@/lib/format";
import type { OpeningImportPreview, OpeningImportReport } from "@/types";

const STATUS_VARIANT: Record<string, string> = {
  valid: "text-[var(--color-primary-strong)]",
  invalid: "text-red-700",
  duplicate: "text-amber-800",
  conflict: "text-amber-800",
};

/**
 * Bulk opening-stock import (Phase 4C).
 *
 * Two-step by design: preview classifies every row (valid / invalid / duplicate
 * / conflict), and only a completely clean preview enables the confirm button.
 * The commit re-validates server-side and posts the whole file in one
 * transaction, so the shop never ends up with half a spreadsheet applied.
 */
export function OpeningImportTab() {
  const t = useTranslations("products.openingImport");
  const locale = useLocale();
  const [preview, setPreview] = useState<OpeningImportPreview | null>(null);
  const [report, setReport] = useState<OpeningImportReport | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function previewFile(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    if (!file) return;
    setError("");
    setReport(null);
    setPreview(null);
    if (!/\.(csv|xlsx|xlsm)$/i.test(file.name)) {
      setError("file");
      return;
    }
    setBusy(true);
    try {
      const form = new FormData();
      form.append("file", file);
      setPreview(
        await browserRequest<OpeningImportPreview>(
          "/api/inventory-ops/inventory/opening/imports/preview",
          { method: "POST", body: form },
        ),
      );
    } catch (err) {
      setError(networkError(err));
    } finally {
      setBusy(false);
      event.target.value = "";
    }
  }

  async function commit() {
    if (!preview?.can_commit) return;
    const rows = preview.rows.map((row) => row.data).filter(Boolean);
    setBusy(true);
    try {
      const response = await browserRequest<OpeningImportReport>(
        "/api/inventory-ops/inventory/opening/imports/commit",
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Idempotency-Key": newIdempotencyKey(),
          },
          body: JSON.stringify({ filename: preview.filename, rows }),
        },
      );
      setReport(response);
      setPreview(null);
    } catch (err) {
      setError(networkError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="max-w-3xl space-y-4">
      <div>
        <h3 className="font-semibold">{t("title")}</h3>
        <p className="text-xs text-[var(--color-muted-foreground)]">{t("subtitle")}</p>
      </div>

      <a
        href="/api/inventory-ops/inventory/opening/template"
        download="shopflow-opening-stock.xlsx"
        className={`${secondaryButton} w-fit`}
      >
        <Download size={16} aria-hidden="true" />
        {t("downloadTemplate")}
      </a>

      <div className="min-w-0">
        <label className="block text-sm font-medium">{t("choose")}</label>
        {/* A raw file input has an intrinsic width wider than a phone; without
            w-full it widens the whole document instead of fitting the card. */}
        <input
          type="file"
          accept=".csv,.xlsx,.xlsm"
          onChange={previewFile}
          disabled={busy}
          className="mt-1 w-full text-xs"
        />
        <p className="mt-1 text-xs text-[var(--color-muted-foreground)]">{t("limits")}</p>
      </div>

      {busy && <p className="text-sm">{preview ? t("committing") : t("uploading")}</p>}
      {error && (
        <p role="alert" className="text-sm text-red-700">
          {t(`errors.${error}` as never)}
        </p>
      )}

      {report && (
        <div className="rounded-lg border border-[var(--color-border)] p-3">
          <h4 className="flex items-center gap-2 font-semibold">
            <Check size={16} aria-hidden="true" className="text-[var(--color-primary-strong)]" />
            {t("result")}
          </h4>
          <p className="text-sm">
            {t("posted")}: {report.posted} · {t("requested")}: {report.requested}
          </p>
        </div>
      )}

      {preview && (
        <div className="space-y-3">
          <dl className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-4">
            <div>
              <dt className="text-[var(--color-muted-foreground)]">{t("total")}</dt>
              <dd className="font-semibold">{preview.total_rows}</dd>
            </div>
            <div>
              <dt className="text-[var(--color-muted-foreground)]">{t("valid")}</dt>
              <dd className="font-semibold">{preview.valid_count}</dd>
            </div>
            <div>
              <dt className="text-[var(--color-muted-foreground)]">{t("invalid")}</dt>
              <dd className="font-semibold">{preview.invalid_count}</dd>
            </div>
            <div>
              <dt className="text-[var(--color-muted-foreground)]">{t("duplicate")}</dt>
              <dd className="font-semibold">{preview.duplicate_count}</dd>
            </div>
            <div>
              <dt className="text-[var(--color-muted-foreground)]">{t("conflict")}</dt>
              <dd className="font-semibold">{preview.conflict_count}</dd>
            </div>
          </dl>

          {!preview.can_commit && (
            <p className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
              <AlertTriangle size={16} aria-hidden="true" className="mt-0.5 shrink-0" />
              {t("mustBeClean")}
            </p>
          )}

          {/* Scrolls in both axes: a narrow phone cannot fit six columns, and an
              unbounded table would widen the whole document instead. */}
          <div className="max-h-80 overflow-auto rounded-lg border border-[var(--color-border)]">
            <table className="w-full min-w-[32rem] text-left text-xs">
              <thead className="sticky top-0 bg-[var(--color-muted)]">
                <tr>
                  <th className="px-2 py-1">{t("row")}</th>
                  <th className="px-2 py-1">SKU</th>
                  <th className="px-2 py-1">{t("product")}</th>
                  <th className="px-2 py-1">{t("quantity")}</th>
                  <th className="px-2 py-1">{t("status")}</th>
                  <th className="px-2 py-1">{t("detail")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--color-border)]">
                {preview.rows.map((row) => (
                  <tr key={row.row}>
                    <td className="px-2 py-1">{row.row}</td>
                    <td className="px-2 py-1 font-mono">{row.sku ?? "—"}</td>
                    <td className="px-2 py-1">
                      {row.product_name ??
                        (locale === "bn" ? row.product_name_bn : null) ??
                        "—"}
                    </td>
                    <td className="px-2 py-1 tabular-nums">
                      {row.base_quantity
                        ? `${formatQuantity(row.base_quantity, locale)} ${row.base_unit ?? ""}`
                        : "—"}
                    </td>
                    <td className={`px-2 py-1 font-semibold ${STATUS_VARIANT[row.status] ?? ""}`}>
                      {t(`statuses.${row.status}` as never)}
                    </td>
                    <td className="px-2 py-1 text-[var(--color-muted-foreground)]">
                      {row.errors.map((e) => e.message).join("; ") || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <button
            className={primaryButton}
            onClick={commit}
            disabled={busy || !preview.can_commit}
          >
            <Upload size={16} aria-hidden="true" />
            {t("commit")}
          </button>
        </div>
      )}
    </Card>
  );
}

function networkError(err: unknown): string {
  const code = (err as ApiError | undefined)?.code;
  return code === "validation_error" ? "invalid" : "unknown";
}
