"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Search,
  User,
  Minus,
  Plus,
  Trash2,
  CheckCircle2,
  AlertTriangle,
  X,
  Scale,
} from "lucide-react";
import { useTranslations } from "next-intl";
import { Link, useRouter } from "@/i18n/navigation";
import { ApiError, browserRequest, newIdempotencyKey } from "@/lib/api-client";
import { formatBDT, localizedName, formatNumber, formatQuantity } from "@/lib/format";
import { fieldClass, localDigits, minorUnits, primaryButton, secondaryButton } from "@/components/ui/pos-form";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { EmptyState } from "@/components/ui/empty-state";
import type {
  CounterOut,
  CustomerOut,
  InvoiceCreate,
  InvoiceCreateOut,
  Paginated,
  ProductOut,
} from "@/types";
import type { Locale } from "@/i18n/config";

type CartLine = {
  /** Stable key: a catalog product can appear once per price. */
  key: string;
  product?: ProductOut;
  custom?: { name_en: string; name_bn: string };
  qty: number; // catalog units, or kg for weighed lines
  weighed: boolean;
  pricePerUnit: number; // catalogue price, or the per-kg price
  priceOverride: number | null;
  labelEn: string;
  labelBn: string;
  unit: string;
};

type PayMethod = "cash" | "bkash" | "nagad";

function parseDecimal(value: string | null | undefined): number {
  const n = value == null ? NaN : parseFloat(value);
  return Number.isFinite(n) ? n : 0;
}

/** Round money to poisha, matching the server's Decimal quantize. */
function toCents(amount: number): number {
  return Math.round(amount * 100);
}

/** Parse a user-typed decimal amount, tolerating local digits and spaces. */
function decimalInput(raw: string): number | null {
  const text = localDigits(raw.trim());
  if (!/^\d{1,9}(\.\d{1,3})?$/.test(text)) return null;
  return Number(text);
}

/** Format kilograms the way the receipt does: up to 3 decimals, no padding. */
function formatKg(value: number): string {
  return String(Number(value.toFixed(3)));
}

function BillingDialog({ titleId, dismiss, children }: {
  titleId: string;
  dismiss?: () => void;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  return (
    <dialog ref={dialog} aria-labelledby={titleId} onCancel={(event) => { event.preventDefault(); dismiss?.(); }}
      className="fixed inset-0 m-0 h-full max-h-none w-full max-w-none items-end justify-center bg-transparent p-4 open:flex backdrop:bg-black/40 sm:items-center">
      {children}
    </dialog>
  );
}

export function BillingClient({
  locale,
  products,
  counters,
  customers,
  canRedeem,
  canOverridePrice,
  canCustomItem,
}: {
  locale: Locale;
  products: ProductOut[];
  counters: CounterOut[];
  customers: CustomerOut[];
  canRedeem: boolean;
  canOverridePrice: boolean;
  canCustomItem: boolean;
}) {
  const t = useTranslations("billing");
  const receiptsText = useTranslations("receipts");
  const customersText = useTranslations("customers");
  const router = useRouter();

  // ----- cart state --------------------------------------------------------
  const [query, setQuery] = useState("");
  const [cart, setCart] = useState<CartLine[]>([]);
  const [counterId, setCounterId] = useState(counters[0]?.id ?? "");
  const [customer, setCustomer] = useState<CustomerOut | null>(null);
  const [customerQuery, setCustomerQuery] = useState("");
  const [customerSearch, setCustomerSearch] = useState<{ query: string; items: CustomerOut[]; failed?: boolean } | null>(null);
  const [redeemInput, setRedeemInput] = useState("");
  const [paymentMode, setPaymentMode] = useState<"full" | "partial" | "due">("full");
  const [partial, setPartial] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const pending = useRef<InvoiceCreate | null>(null);
  const [discount, setDiscount] = useState("0");
  const [payMethod, setPayMethod] = useState<PayMethod>("cash");
  const [confirming, setConfirming] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<InvoiceCreateOut | null>(null);
  const [idemKey, setIdemKey] = useState(() => newIdempotencyKey());

  // ----- weighed-item entry ------------------------------------------------
  const [weightFor, setWeightFor] = useState<{ product: ProductOut } | null>(null);
  const [customOpen, setCustomOpen] = useState(false);
  const [weightInput, setWeightInput] = useState("");
  const [weightUnit, setWeightUnit] = useState<"kg" | "gram">("kg");
  const [priceInput, setPriceInput] = useState("");
  const [customName, setCustomName] = useState("");

  // Keep the page under a modal from scrolling — on touch devices the CATALOG
  // behind the dialog otherwise moves and steals taps meant for the buttons.
  const modalOpen = confirming || receipt !== null || weightFor !== null || customOpen;
  useEffect(() => {
    if (!modalOpen) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previous;
    };
  }, [modalOpen]);

  const customerTerm = customerQuery.trim();
  useEffect(() => {
    if (!customerTerm) return;
    const abort = new AbortController();
    const timer = setTimeout(async () => {
      const query = new URLSearchParams({ q: customerTerm, active: "true", limit: "30" });
      try {
        const matches = await browserRequest<Paginated<CustomerOut>>("/api/customers?" + query, { signal: abort.signal });
        if (!abort.signal.aborted) setCustomerSearch({ query: customerTerm, items: matches.items });
      } catch {
        if (!abort.signal.aborted) setCustomerSearch({ query: customerTerm, items: [], failed: true });
      }
    }, 250);
    return () => { clearTimeout(timer); abort.abort(); };
  }, [customerTerm]);
  const loadingCustomers = Boolean(customerTerm && customerSearch?.query !== customerTerm);
  const customerOptions = customerTerm ? (loadingCustomers ? [] : customerSearch?.items ?? []) : customers;
  const candidates = customer && !customerOptions.some((row) => row.id === customer.id)
    ? [customer, ...customerOptions] : customerOptions;

  // ----- derived -----------------------------------------------------------
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return products;
    return products.filter(
      (p) =>
        p.name_en.toLowerCase().includes(q) ||
        p.name_bn.toLowerCase().includes(q) ||
        p.sku.toLowerCase().includes(q) ||
        (p.barcode ?? "").toLowerCase().includes(q),
    );
  }, [products, query]);

  /** Cart amount in poisha. Weighed lines multiply kg by the per-kg price. */
  const lineCents = (line: CartLine) => toCents(line.qty * line.pricePerUnit);
  const totals = cart.reduce((sum, line) => {
    const amount = lineCents(line);
    return {
      subtotal: sum.subtotal + amount,
      eligible: sum.eligible + (line.product?.loyalty_eligible === false ? 0 : amount),
    };
  }, { subtotal: 0, eligible: 0 });
  const manual = minorUnits(discount || "0");
  const discountInvalid = manual === null || manual > 99_999_999 || (cart.length > 0 && manual >= totals.subtotal);
  const maxPoints = customer && customer.points_balance >= 300 && canRedeem
    ? Math.max(0, Math.min(Math.floor(customer.points_balance / 100), Math.floor((totals.eligible - (manual ?? 0)) / 10000)) * 100)
    : 0;
  const redeemText = localDigits(redeemInput.trim());
  const redeemPoints = redeemText ? Number(redeemText) : 0;
  const redemptionInvalid = !/^\d*$/.test(redeemText) || !Number.isSafeInteger(redeemPoints) ||
    redeemPoints > maxPoints || redeemPoints % 100 !== 0;
  const totalCents = Math.max(0, totals.subtotal - (manual ?? 0) - (redemptionInvalid ? 0 : redeemPoints * 100));
  const partialCents = minorUnits(partial);
  const partialInvalid = paymentMode === "partial" &&
    (partialCents === null || partialCents <= 0 || partialCents >= totalCents || partialCents > 9_999_999_999);
  const paidCents = paymentMode === "full" ? totalCents : paymentMode === "partial" ? partialCents ?? 0 : 0;
  const dueCents = Math.max(0, totalCents - paidCents);
  const subtotal = totals.subtotal / 100;
  const discountNum = (manual ?? 0) / 100;
  const total = totalCents / 100;
  const canSubmit = cart.length > 0 && counterId !== "" && !discountInvalid && !redemptionInvalid
    && !partialInvalid && (paymentMode === "full" || (Boolean(customer?.phone) && totalCents > 0)) && !submitting;

  // ----- cart ops ----------------------------------------------------------
  function addToCart(product: ProductOut) {
    setReceipt(null);
    setErrorCode(null);
    // Weighed products need an explicit weight, so they open the keypad first.
    if (product.weighed) {
      setWeightFor({ product });
      return;
    }
    setCart((prev) => {
      const found = prev.find((l) => l.key === product.id);
      if (found) {
        return prev.map((l) => (l.key === product.id ? { ...l, qty: l.qty + 1 } : l));
      }
      return [
        ...prev,
        {
          key: product.id,
          product,
          qty: 1,
          weighed: false,
          pricePerUnit: parseDecimal(product.price),
          priceOverride: null,
          labelEn: product.name_en,
          labelBn: product.name_bn,
          unit: product.unit,
        },
      ];
    });
  }

  /** Commit a weighed catalog line: quantity is stored in the base unit (kg). */
  function addWeighedLine(product: ProductOut, kg: number, pricePerKg: number) {
    setReceipt(null);
    setErrorCode(null);
    const override = product.price_per_kg != null && Math.abs(pricePerKg - parseDecimal(product.price_per_kg)) > 0.0001
      ? pricePerKg
      : null;
    // Same product at a different agreed price is a distinct, auditable line.
    const key = `${product.id}:${pricePerKg.toFixed(2)}`;
    setCart((prev) => [
      ...prev,
      {
        key,
        product,
        qty: kg,
        weighed: true,
        pricePerUnit: pricePerKg,
        priceOverride: override,
        labelEn: product.name_en,
        labelBn: product.name_bn,
        unit: "kg",
      },
    ]);
    setWeightFor(null);
  }

  function addCustomLine(entry: { name: string; kg: number; pricePerKg: number }) {
    setReceipt(null);
    setErrorCode(null);
    setCart((prev) => [
      ...prev,
      {
        key: `custom:${entry.name.toLowerCase()}:${entry.pricePerKg.toFixed(2)}:${prev.length}`,
        custom: { name_en: entry.name, name_bn: entry.name },
        qty: entry.kg,
        weighed: true,
        pricePerUnit: entry.pricePerKg,
        priceOverride: null,
        labelEn: entry.name,
        labelBn: entry.name,
        unit: "kg",
      },
    ]);
    setCustomOpen(false);
  }

  function setQty(key: string, qty: number) {
    setCart((prev) =>
      qty <= 0
        ? prev.filter((l) => l.key !== key)
        : prev.map((l) => (l.key === key ? { ...l, qty } : l)),
    );
  }

  /** Edit an existing weighed line's weight, keeping its agreed price. */
  function setWeight(key: string, kg: number) {
    setCart((prev) =>
      kg <= 0
        ? prev.filter((l) => l.key !== key)
        : prev.map((l) => (l.key === key ? { ...l, qty: kg } : l)),
    );
  }

  function removeLine(key: string) {
    setCart((prev) => prev.filter((l) => l.key !== key));
  }

  function resetBill() {
    setCart([]);
    setCustomer(null);
    setCustomerQuery("");
    setCustomerSearch(null);
    setRedeemInput("");
    setPaymentMode("full");
    setPartial("");
    setUncertain(false);
    pending.current = null;
    setDiscount("0");
    setPayMethod("cash");
    setErrorCode(null);
    setReceipt(null);
    setConfirming(false);
    setWeightFor(null);
    setCustomOpen(false);
    setWeightInput("");
    setWeightUnit("kg");
    setPriceInput("");
    setCustomName("");
    setIdemKey(newIdempotencyKey()); // a new bill gets a new idempotency key
    // A fresh bill starts at the top of the catalog, not wherever the last
    // modal happened to leave the page scrolled.
    if (typeof window !== "undefined") window.scrollTo({ top: 0 });
  }

  // ----- submit -------------------------------------------------------------
  async function submit() {
    if (submitting) return;
    setSubmitting(true);
    setErrorCode(null);
    const body: InvoiceCreate = pending.current ?? {
      counter_id: counterId,
      customer_id: customer?.id ?? null,
      items: cart.filter((l) => l.product).map((l) => ({
        product_id: (l.product as ProductOut).id,
        quantity: l.weighed ? formatKg(l.qty) : String(l.qty),
        line_discount: "0",
        ...(l.priceOverride !== null ? { price_override: l.priceOverride.toFixed(2) } : {}),
      })),
      custom_items: cart.filter((l) => l.custom).map((l) => ({
        name_en: l.custom!.name_en,
        name_bn: l.custom!.name_bn,
        weight: formatKg(l.qty),
        weight_unit: "kg" as const,
        price_per_kg: l.pricePerUnit.toFixed(2),
        line_discount: "0",
      })),
      discount_total: discountNum.toFixed(2),
      payments: paidCents === 0 ? [] : [{ method: payMethod, ...(paymentMode === "partial" ? { amount: (paidCents / 100).toFixed(2) } : {}) }],
      allow_due: paymentMode !== "full",
      redeem_points: redeemPoints,
    };
    pending.current = body;
    try {
      const res = await fetch("/api/billing/invoices", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": idemKey,
        },
        body: JSON.stringify(body),
      });
      const payload = await res.json();
      if (!res.ok) {
        throw new ApiError(
          payload.error ?? `HTTP ${res.status}`,
          res.status,
          payload.code ?? "unknown",
          payload.details ?? {},
        );
      }
      pending.current = null;
      setUncertain(false);
      setReceipt(payload as InvoiceCreateOut);
      setConfirming(false);
    } catch (err) {
      if (!(err instanceof ApiError) || err.status >= 500) {
        setUncertain(true);
        setErrorCode("retryBill");
        return;
      }
      pending.current = null;
      setUncertain(false);
      setConfirming(false);
      if (err.status === 401) {
        router.replace("/login");
        return;
      }
      setErrorCode(err.code || "unknown");
    } finally {
      setSubmitting(false);
    }
  }

  // =========================================================================
  return (
    <div className="grid gap-4 lg:grid-cols-3">
      {/* ------------------------- left: catalog ------------------------- */}
      <div className="min-w-0 lg:col-span-2">
        <div className="mb-4">
          <h1 className="text-xl font-bold text-[var(--color-ink)] sm:text-2xl">
            {t("title")}
          </h1>
          <p className="text-sm text-[var(--color-muted-foreground)]">
            {t("subtitle")}
          </p>
        </div>

        <Link href="/invoices" className={secondaryButton + " mb-3 mr-2"}>{receiptsText("history")}</Link>
        {canCustomItem && (
          <button
            type="button"
            onClick={() => {
              setCustomName("");
              setWeightInput("");
              setWeightUnit("kg");
              setPriceInput("");
              setCustomOpen(true);
            }}
            className={secondaryButton + " mb-3 mr-2"}
            data-testid="loose-item-button"
          >
            <Scale className="h-4 w-4" aria-hidden="true" />
            {t("weighed.customTab")}
          </button>
        )}
        {cart.length > 0 && (
          <a href="#checkout-cart" className={secondaryButton + " sticky top-16 z-10 mb-3 lg:hidden"}>{t("viewCart", { count: cart.length })}</a>
        )}
        <label className="mb-4 flex min-h-[52px] items-center gap-3 rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] px-4">
              <Search className="h-5 w-5 text-[var(--color-muted-foreground)]" aria-hidden="true" />
              <input
                type="search"
                placeholder={t("searchProducts")}
                aria-label={t("searchProducts")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                className="w-full bg-transparent text-base outline-none placeholder:text-[var(--color-muted-foreground)]"
              />
            </label>
            {filtered.length ? (
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-4">
                {filtered.map((p) => {
                  const outOfStock = p.is_stock_tracked !== false && parseDecimal(p.stock_on_hand) <= 0;
                  return (
                    <button
                      key={p.id}
                      type="button"
                      disabled={outOfStock}
                      onClick={() => addToCart(p)}
                      data-testid="product-card"
                      data-sku={p.sku}
                      data-stock={p.stock_on_hand}
                      data-weighed={p.weighed ? "true" : "false"}
                      data-name={localizedName(p.name_en, p.name_bn, locale)}
                      className="min-h-[96px] cursor-pointer rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3 text-left transition-colors duration-150 hover:border-[var(--color-primary)] hover:bg-[var(--color-primary-050)] disabled:opacity-50"
                    >
                      <p className="line-clamp-2 text-sm font-semibold">
                        {localizedName(p.name_en, p.name_bn, locale)}
                      </p>
                      <p className="mt-1 text-xs text-[var(--color-muted-foreground)]">
                        {p.sku} ·{" "}
                        {p.weighed
                          ? `${formatQuantity(p.stock_on_hand, locale)} ${t("weighed.unitKg")}`
                          : `${formatNumber(p.stock_on_hand, locale)} ${p.unit}`}
                      </p>
                      <p className="mt-1 text-base font-bold text-[var(--color-primary)]">
                        {formatBDT(p.price, locale)}
                        {p.weighed && (
                          <span className="ml-1 text-xs font-medium text-[var(--color-muted-foreground)]">
                            /{t("weighed.unitKg")}
                          </span>
                        )}
                      </p>
                    </button>
                  );
                })}
              </div>
        ) : (
          <EmptyState title={t("emptyCart")} hint={t("emptyCartHint")} />
        )}
      </div>

      {/* ------------------------- right: cart -------------------------- */}
      <div id="checkout-cart" className="h-fit min-w-0 scroll-mt-28 lg:sticky lg:top-20">
      <Card>
        <CardHeader>
          <CardTitle>{t("cart")}</CardTitle>
          <Badge variant="outline">
            {t("itemsCount", { count: cart.reduce((n, l) => n + l.qty, 0) })}
          </Badge>
        </CardHeader>

        {/* counter selector */}
        <label className="mb-3 block">
          <span className="mb-1 block text-xs font-semibold uppercase tracking-wide text-[var(--color-muted-foreground)]">
            {t("counter")}
          </span>
          <select
            value={counterId}
            onChange={(e) => setCounterId(e.target.value)}
            className="min-h-[44px] w-full rounded-lg border border-[var(--color-border)] bg-[var(--color-card)] px-3 text-sm font-medium"
          >
            {counters.map((c) => (
              <option key={c.id} value={c.id}>
                {c.code} · {localizedName(c.name_en, c.name_bn, locale)}
              </option>
            ))}
          </select>
        </label>

        <div className="mb-3 space-y-2">
          <label className="block text-sm font-medium">
            <span className="mb-1 block">{t("searchCustomers")}</span>
            <input type="search" value={customerQuery} maxLength={160} className={fieldClass}
              onChange={(event) => setCustomerQuery(event.target.value)} />
          </label>
          <div>
            <label htmlFor="billing-customer" className="mb-1 flex items-center gap-1 text-sm font-medium">
              <User size={15} aria-hidden="true" />{t("customer")}
            </label>
            <select id="billing-customer" value={customer?.id ?? ""} className={fieldClass}
              onChange={(event) => {
                const picked = candidates.find((row) => row.id === event.target.value) ?? null;
                setCustomer(picked);
                setRedeemInput("");
                if (!picked?.phone) setPaymentMode("full");
              }}>
              <option value="">{t("noCustomer")}</option>
              {candidates.map((row) => (
                <option key={row.id} value={row.id}>
                  {localizedName(row.name, row.name_bn, locale)}{row.phone ? " · " + row.phone : ""}
                </option>
              ))}
            </select>
          </div>
          {customerTerm && (
            <p className="text-xs text-[var(--color-muted-foreground)]" role="status">
              {loadingCustomers ? t("loadingCustomers") : customerSearch?.failed ? t("errors.network") :
                t("customerMatches", { count: customerOptions.length })}
            </p>
          )}
          {customer && <p className="text-sm font-medium">{t("openingPoints", { count: customer.points_balance })}</p>}
        </div>

        {/* cart lines */}
        {cart.length === 0 ? (
          <EmptyState title={t("emptyCart")} hint={t("emptyCartHint")} />
        ) : (
          <ul className="divide-y divide-[var(--color-border)]">
            {cart.map((l) => (
              <li key={l.key} className="flex items-center gap-2 py-2" data-testid="cart-line">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-semibold">
                    {localizedName(l.labelEn, l.labelBn, locale)}
                  </p>
                  <p className="text-xs text-[var(--color-muted-foreground)]">
                    {l.weighed
                      ? `${formatBDT(l.pricePerUnit, locale)} ${t("weighed.perKg")}`
                      : `${formatBDT(l.pricePerUnit, locale)} ${t("each")}`}
                    {l.priceOverride !== null && (
                      <span className="ml-1 rounded bg-amber-100 px-1 text-[10px] font-semibold text-amber-900">
                        {t("weighed.overrideTitle")}
                      </span>
                    )}
                  </p>
                </div>
                {l.weighed ? (
                  <div className="flex items-center gap-1">
                    <input
                      inputMode="decimal"
                      aria-label={`${t("weighed.weight")} ${l.labelEn}`}
                      value={formatKg(l.qty)}
                      onChange={(event) => {
                        const next = decimalInput(event.target.value);
                        if (next !== null) setWeight(l.key, next);
                      }}
                      className="h-11 w-20 rounded-lg border border-[var(--color-border)] px-2 text-right text-base tabular-nums"
                    />
                    <span className="text-sm font-medium">{t("weighed.unitKg")}</span>
                  </div>
                ) : (
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      aria-label={`${t("qty")} −`}
                      onClick={() => setQty(l.key, l.qty - 1)}
                      className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg border border-[var(--color-border)] hover:bg-[var(--color-muted)]"
                    >
                      <Minus className="h-4 w-4" aria-hidden="true" />
                    </button>
                    <span className="w-6 text-center text-sm font-bold tabular-nums">
                      {l.qty}
                    </span>
                    <button
                      type="button"
                      aria-label={`${t("qty")} +`}
                      onClick={() => setQty(l.key, l.qty + 1)}
                      className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg border border-[var(--color-border)] hover:bg-[var(--color-muted)]"
                    >
                      <Plus className="h-4 w-4" aria-hidden="true" />
                    </button>
                  </div>
                )}
                <button
                  type="button"
                  aria-label={t("remove")}
                  onClick={() => removeLine(l.key)}
                  className="flex h-11 w-11 cursor-pointer items-center justify-center rounded-lg text-red-600 hover:bg-red-50"
                >
                  <Trash2 className="h-4 w-4" aria-hidden="true" />
                </button>
                <p className="min-w-14 text-right text-sm font-bold tabular-nums" data-testid="line-total">
                  {formatBDT(lineCents(l) / 100, locale)}
                </p>
              </li>
            ))}
          </ul>
        )}

        {/* discount */}
        <label className="mt-3 block">
          <span className="mb-1 block text-xs font-semibold uppercase tracking-wide text-[var(--color-muted-foreground)]">
            {t("discountLabel")}
          </span>
          <input
            inputMode="decimal"
            aria-invalid={discountInvalid}
            aria-describedby={discountInvalid ? "billing-discount-error" : undefined}
            value={discount}
            onChange={(e) => setDiscount(e.target.value)}
            className="min-h-[44px] w-full rounded-lg border border-[var(--color-border)] bg-[var(--color-card)] px-3 text-sm font-medium tabular-nums"
          />
        </label>

        {discountInvalid && <p id="billing-discount-error" className="mt-1 text-sm text-red-700">{t("invalidDiscount")}</p>}

        {customer && canRedeem && (
          <div className="mt-3 space-y-1">
            <label className="block text-sm font-medium">
              <span className="mb-1 block">{t("redeem")}</span>
              <input inputMode="numeric" value={redeemInput} onChange={(event) => setRedeemInput(event.target.value)}
                className={fieldClass} placeholder="0" disabled={!maxPoints && !redeemInput}
                aria-invalid={redemptionInvalid} aria-describedby="billing-redemption-hint" />
            </label>
            <p id="billing-redemption-hint" className={"text-xs " + (redemptionInvalid ? "text-red-700" : "text-[var(--color-muted-foreground)]")}>
              {customer.points_balance < 300 ? t("redemptionLocked")
                : maxPoints ? t("redemptionRange", { max: maxPoints }) : t("redemptionIneligible")}
            </p>
          </div>
        )}

        {/* totals */}
        <dl className="mt-4 space-y-2 border-t border-[var(--color-border)] pt-4 text-sm">
          <div className="flex justify-between">
            <dt>{t("subtotal")}</dt>
            <dd className="tabular-nums">{formatBDT(subtotal, locale)}</dd>
          </div>
          <div className="flex justify-between">
            <dt>{t("discount")}</dt>
            <dd className="tabular-nums text-red-600">−{formatBDT(discountNum, locale)}</dd>
          </div>
          {!redemptionInvalid && redeemPoints > 0 && <div className="flex justify-between gap-2">
            <dt>{t("loyaltyDiscount")}</dt><dd className="tabular-nums">−{formatBDT(redeemPoints, locale)}</dd>
          </div>}
          <div className="flex justify-between text-base font-bold">
            <dt>{t("total")}</dt>
            <dd className="tabular-nums text-[var(--color-primary)]">
              {formatBDT(total, locale)}
            </dd>
          </div>
        </dl>

        <div className="mt-4 space-y-1">
          <label htmlFor="billing-payment-type" className="block text-sm font-medium">{t("paymentType")}</label>
          <select id="billing-payment-type" value={paymentMode} className={fieldClass}
            onChange={(event) => setPaymentMode(event.target.value as typeof paymentMode)}>
            <option value="full">{t("paymentFull")}</option>
            <option value="partial" disabled={!customer?.phone}>{t("paymentPartial")}</option>
            <option value="due" disabled={!customer?.phone}>{t("paymentDue")}</option>
          </select>
        </div>
        {!customer?.phone && <p className="mt-1 text-xs text-[var(--color-muted-foreground)]">{t("customerRequiredForDue")}</p>}
        {paymentMode === "partial" && (
          <div className="mt-3 space-y-1">
            <label htmlFor="billing-payment-amount" className="block text-sm font-medium">{t("amountReceived")}</label>
            <input id="billing-payment-amount" inputMode="decimal" value={partial} className={fieldClass}
              onChange={(event) => setPartial(event.target.value)} aria-invalid={partialInvalid && partial !== ""}
              aria-describedby={partialInvalid && partial !== "" ? "billing-partial-error" : undefined} />
            {partialInvalid && partial !== "" && <p id="billing-partial-error" className="text-xs text-red-700">{t("invalidPartial")}</p>}
          </div>
        )}
        {paymentMode !== "full" && <div className="mt-3 flex items-center justify-between gap-3 rounded-lg bg-amber-50 p-3 text-sm font-semibold text-amber-900">
          <span>{t("remainingDue")}</span><span className="tabular-nums">{formatBDT(dueCents / 100, locale)}</span>
        </div>}

        {paymentMode !== "due" && totalCents > 0 && <>
        <p className="mb-2 mt-4 text-xs font-semibold uppercase tracking-wide text-[var(--color-muted-foreground)]">
          {t("payWith")}
        </p>
        <div className="grid grid-cols-3 gap-2">
          {(["cash", "bkash", "nagad"] as PayMethod[]).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => setPayMethod(m)}
              aria-pressed={payMethod === m}
              className={`min-h-[44px] cursor-pointer rounded-lg border text-xs font-semibold transition-colors duration-150 ${
                payMethod === m
                  ? "border-[var(--color-primary)] bg-[var(--color-primary)] text-white"
                  : "border-[var(--color-border)] hover:bg-[var(--color-primary-100)]"
              }`}
            >
              {t(`pay${m[0].toUpperCase()}${m.slice(1)}` as never)}
            </button>
          ))}
        </div>

        </>}

        {/* error surface */}
        {errorCode && !confirming ? (
          <p
            role="alert"
            data-testid="billing-error"
            className="mt-3 flex items-start gap-2 rounded-lg bg-red-50 px-3 py-2 text-sm font-medium text-red-700"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            {t.has("errors." + errorCode) ? t("errors." + errorCode) : t("errors.unknown")}
          </p>
        ) : null}

        {/* finalize */}
        <button
          type="button"
          disabled={!canSubmit}
          onClick={() => setConfirming(true)}
          className="mt-4 min-h-[52px] w-full cursor-pointer rounded-xl bg-[var(--color-primary)] text-base font-bold text-white transition-colors duration-150 hover:bg-[var(--color-primary-strong)] disabled:cursor-not-allowed disabled:opacity-50"
        >
          {t("finalize")}
        </button>
      </Card>
      </div>

      {/* --------------------- weighed catalog item --------------------- */}
      {weightFor ? (
        <WeighedDialog
          titleId="billing-weight-title"
          title={t("weighed.title")}
          subtitle={t("weighed.forProduct", { name: localizedName(weightFor.product.name_en, weightFor.product.name_bn, locale) })}
          weightInput={weightInput}
          setWeightInput={setWeightInput}
          weightUnit={weightUnit}
          setWeightUnit={setWeightUnit}
          priceInput={priceInput}
          setPriceInput={setPriceInput}
          priceLabel={t("weighed.pricePerKg")}
          cataloguePrice={weightFor.product.price}
          available={weightFor.product.stock_on_hand}
          locale={locale}
          canOverridePrice={canOverridePrice}
          onCancel={() => setWeightFor(null)}
          onConfirm={(kg, price) => addWeighedLine(weightFor.product, kg, price)}
        />
      ) : null}

      {/* ------------------------- custom loose item --------------------- */}
      {customOpen ? (
        <BillingDialog titleId="billing-custom-title" dismiss={() => setCustomOpen(false)}>
          <div className="w-full max-w-md rounded-2xl bg-[var(--color-card)] p-5 shadow-xl">
            <div className="flex items-start justify-between">
              <h2 id="billing-custom-title" className="text-lg font-bold">{t("weighed.customTitle")}</h2>
              <button
                type="button"
                aria-label={t("cancel")}
                onClick={() => setCustomOpen(false)}
                className="grid size-11 shrink-0 cursor-pointer place-items-center rounded-lg hover:bg-[var(--color-muted)]"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>
            <p className="mt-1 text-sm text-[var(--color-muted-foreground)]">{t("weighed.customHint")}</p>
            <div className="mt-4 space-y-3">
              <label className="block text-sm font-medium">
                <span className="mb-1 block">{t("weighed.name")}</span>
                <input
                  value={customName}
                  maxLength={200}
                  placeholder={t("weighed.namePlaceholder")}
                  onChange={(event) => setCustomName(event.target.value)}
                  className={fieldClass}
                  data-testid="loose-name"
                />
              </label>
              <WeightFields
                weightInput={weightInput}
                setWeightInput={setWeightInput}
                weightUnit={weightUnit}
                setWeightUnit={setWeightUnit}
                priceInput={priceInput}
                setPriceInput={setPriceInput}
                priceLabel={t("weighed.pricePerKgLabel")}
                locale={locale}
              />
            </div>
            <LooseActions
              weightInput={weightInput}
              weightUnit={weightUnit}
              priceInput={priceInput}
              nameValid={customName.trim().length > 0}
              onCancel={() => setCustomOpen(false)}
              onConfirm={(kg, price) => addCustomLine({ name: customName.trim(), kg, pricePerKg: price })}
            />
          </div>
        </BillingDialog>
      ) : null}

      {/* ------------------------- confirm dialog ------------------------ */}
      {confirming && !receipt ? (
        <BillingDialog titleId="billing-confirm-title" dismiss={submitting || uncertain ? undefined : () => setConfirming(false)}>
          <div className="flex max-h-[90dvh] w-full max-w-md flex-col rounded-2xl bg-[var(--color-card)] shadow-xl">
            <div className="flex items-start justify-between p-5 pb-0">
              <h2 id="billing-confirm-title" className="text-lg font-bold">
                {t("reviewTitle")}
              </h2>
              <button
                type="button"
                aria-label={t("cancel")}
                onClick={() => setConfirming(false)}
                disabled={submitting || uncertain}
                className="grid size-11 shrink-0 cursor-pointer place-items-center rounded-lg hover:bg-[var(--color-muted)] disabled:opacity-50"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto px-5">
              <p className="mt-1 text-sm text-[var(--color-muted-foreground)]">
                {t("reviewBody")}
              </p>
              <dl className="mt-4 space-y-1 pb-4 text-sm">
                <div className="flex justify-between">
                  <dt>{t("subtotal")}</dt>
                  <dd className="tabular-nums">{formatBDT(subtotal, locale)}</dd>
                </div>
                <div className="flex justify-between">
                  <dt>{t("discount")}</dt>
                  <dd className="tabular-nums">−{formatBDT(discountNum, locale)}</dd>
                </div>
                {redeemPoints > 0 && <div className="flex justify-between gap-2">
                  <dt>{t("loyaltyDiscount")}</dt><dd className="tabular-nums">−{formatBDT(redeemPoints, locale)}</dd>
                </div>}
                <div className="flex justify-between text-base font-bold">
                  <dt>{t("total")}</dt>
                  <dd className="tabular-nums text-[var(--color-primary)]">
                    {formatBDT(total, locale)}
                  </dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt>{t("amountReceived")}</dt><dd>{formatBDT(paidCents / 100, locale)}</dd>
                </div>
                {dueCents > 0 && <div className="flex justify-between gap-2">
                  <dt>{t("remainingDue")}</dt><dd>{formatBDT(dueCents / 100, locale)}</dd>
                </div>}
                {paidCents > 0 && <div className="flex justify-between gap-2">
                  <dt>{t("payWith")}</dt>
                  <dd>{t(({ cash: "payCash", bkash: "payBkash", nagad: "payNagad" } as const)[payMethod])}</dd>
                </div>}
              </dl>
              {uncertain && <p role="alert" className="pb-3 text-sm text-red-700">{t("errors.retryBill")}</p>}
            </div>
            <div className="grid grid-cols-2 gap-2 border-t border-[var(--color-border)] p-4">
              <button
                type="button"
                onClick={() => setConfirming(false)}
                disabled={submitting || uncertain}
                className="min-h-[48px] rounded-xl border border-[var(--color-border)] text-sm font-semibold hover:bg-[var(--color-muted)] disabled:opacity-50"
              >
                {t("cancel")}
              </button>
              <button
                type="button"
                onClick={submit}
                disabled={submitting}
                className="min-h-[48px] rounded-xl bg-[var(--color-primary)] text-sm font-bold text-white hover:bg-[var(--color-primary-strong)] disabled:opacity-60"
              >
                {submitting ? t("processing") : uncertain ? t("retry") : t("confirm")}
              </button>
            </div>
          </div>
        </BillingDialog>
      ) : null}

      {/* ------------------------- success receipt ----------------------- */}
      {receipt ? (
        <BillingDialog titleId="billing-success-title" dismiss={resetBill}>
          <div className="max-h-[90dvh] w-full max-w-md overflow-y-auto rounded-2xl bg-[var(--color-card)] p-6 text-center shadow-xl">
            <CheckCircle2
              className="mx-auto h-14 w-14 text-[var(--color-primary)]"
              aria-hidden="true"
            />
            <h2 id="billing-success-title" className="mt-2 text-xl font-bold">
              {t("successTitle")}
            </h2>
            <p className="mt-1 text-sm text-[var(--color-muted-foreground)]">
              {t("successNumber", { number: receipt.invoice_number })}
            </p>
            <div className="mt-2"><Badge variant={receipt.payment_status === "paid" ? "success" : "warning"}>{customersText("paymentStatus." + receipt.payment_status)}</Badge></div>
            <dl className="mx-auto mt-4 max-w-xs space-y-1 text-sm">
              <div className="flex justify-between">
                <dt>{t("successTotal")}</dt>
                <dd className="font-bold tabular-nums">
                  {formatBDT(receipt.total, locale)}
                </dd>
              </div>
              {Number(receipt.loyalty_discount) > 0 && <div className="flex justify-between gap-2"><dt>{t("loyaltyDiscount")}</dt><dd>−{formatBDT(receipt.loyalty_discount, locale)}</dd></div>}
              <div className="flex justify-between gap-2"><dt>{t("amountReceived")}</dt><dd>{formatBDT(receipt.paid_total, locale)}</dd></div>
              <div className="flex justify-between gap-2"><dt>{t("remainingDue")}</dt><dd>{formatBDT(receipt.due_total, locale)}</dd></div>
              {receipt.loyalty_points_balance !== null && <>
                <div className="flex justify-between gap-2"><dt>{t("successPoints")}</dt><dd>+{receipt.loyalty_points_earned}</dd></div>
                <div className="flex justify-between gap-2"><dt>{t("successRedeemed")}</dt><dd>{receipt.loyalty_points_redeemed}</dd></div>
                <div className="flex justify-between gap-2"><dt>{t("successBalance")}</dt><dd>{receipt.loyalty_points_balance}</dd></div>
              </>}
            </dl>
            {Number(receipt.due_total) > 0 && receipt.loyalty_points_balance !== null && (
              <p className="mt-2 text-xs text-[var(--color-muted-foreground)]">{t("earnOnSettlement")}</p>
            )}
            <div className="mt-5 grid gap-2 sm:grid-cols-2">
              <Link className={primaryButton} href={`/invoices/${receipt.id}`}>{receiptsText("open")}</Link>
              <button type="button" onClick={resetBill} className={secondaryButton}>{t("newBill")}</button>
            </div>
          </div>
        </BillingDialog>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Weighed-item entry — a shared keypad used for both catalogue products sold
// by weight and loose items with no catalog row.
// ---------------------------------------------------------------------------

type WeightUnit = "kg" | "gram";

function toKg(value: number, unit: WeightUnit): number {
  return unit === "gram" ? value / 1000 : value;
}

/** Weight + kg/g toggle + per-kg price + live line total. */
function WeightFields({
  weightInput,
  setWeightInput,
  weightUnit,
  setWeightUnit,
  priceInput,
  setPriceInput,
  priceLabel,
  defaultPrice,
  locale,
}: {
  weightInput: string;
  setWeightInput: (v: string) => void;
  weightUnit: WeightUnit;
  setWeightUnit: (u: WeightUnit) => void;
  priceInput: string;
  setPriceInput: (v: string) => void;
  priceLabel: string;
  /** Catalogue per-kg price used when the field is left blank. */
  defaultPrice?: number | null;
  locale: Locale;
}) {
  const t = useTranslations("billing.weighed");
  const weight = decimalInput(weightInput);
  const kg = weight === null ? null : toKg(weight, weightUnit);
  const price = priceInput === "" ? defaultPrice ?? null : decimalInput(priceInput);
  const lineTotal = kg !== null && price !== null ? kg * price : null;
  return (
    <div className="space-y-3">
      <div>
        <span className="mb-1 block text-sm font-medium">{t("weight")}</span>
        <div className="flex gap-2">
          <input
            inputMode="decimal"
            value={weightInput}
            autoFocus
            onChange={(event) => setWeightInput(event.target.value)}
            className={fieldClass + " tabular-nums"}
            placeholder={weightUnit === "gram" ? "250" : "0.250"}
            aria-label={t("weight")}
            data-testid="weight-input"
          />
          <div className="grid shrink-0 grid-cols-2 gap-1" role="group" aria-label={t("weight")}>
            {(["kg", "gram"] as const).map((u) => (
              <button
                key={u}
                type="button"
                onClick={() => setWeightUnit(u)}
                aria-pressed={weightUnit === u}
                data-testid={`unit-${u}`}
                className={
                  "min-w-12 cursor-pointer rounded-lg border px-3 text-sm font-semibold transition-colors " +
                  (weightUnit === u
                    ? "border-[var(--color-primary)] bg-[var(--color-primary)] text-white"
                    : "border-[var(--color-border)] hover:bg-[var(--color-primary-050)]")
                }
              >
                {t(u === "kg" ? "unitKg" : "unitGram")}
              </button>
            ))}
          </div>
        </div>
      </div>
      <label className="block text-sm font-medium">
        <span className="mb-1 block">{priceLabel}</span>
        <input
          inputMode="decimal"
          value={priceInput}
          onChange={(event) => setPriceInput(event.target.value)}
          className={fieldClass + " tabular-nums"}
          placeholder="0.00"
          aria-label={priceLabel}
          data-testid="price-input"
        />
      </label>
      <div className="flex items-center justify-between rounded-lg bg-[var(--color-primary-050)] px-3 py-2">
        <span className="text-sm font-semibold">{t("lineTotal")}</span>
        <span className="text-lg font-bold tabular-nums" data-testid="live-total">
          {lineTotal === null ? "—" : formatBDT(lineTotal, locale)}
        </span>
      </div>
    </div>
  );
}

/** Confirm/cancel buttons for a weighed or loose line with validation errors. */
function LooseActions({
  weightInput,
  weightUnit,
  priceInput,
  nameValid,
  onCancel,
  onConfirm,
}: {
  weightInput: string;
  weightUnit: WeightUnit;
  priceInput: string;
  nameValid: boolean;
  onCancel: () => void;
  onConfirm: (kg: number, pricePerKg: number) => void;
}) {
  const t = useTranslations("billing.weighed");
  const weight = decimalInput(weightInput);
  const kg = weight === null ? null : toKg(weight, weightUnit);
  const price = decimalInput(priceInput);
  const weightValid = kg !== null && kg > 0;
  const priceValid = price !== null && price >= 0;
  const valid = weightValid && priceValid && nameValid;
  return (
    <>
      <div className="mt-5 grid grid-cols-2 gap-2">
        <button type="button" onClick={onCancel} className={secondaryButton}>
          {t("cancel")}
        </button>
        <button
          type="button"
          disabled={!valid}
          onClick={() => kg !== null && price !== null && onConfirm(kg, price)}
          className={primaryButton}
          data-testid="add-weighed"
        >
          {t("add")}
        </button>
      </div>
    </>
  );
}

/** Full weighed-entry dialog for a catalog product: weight, optional override. */
function WeighedDialog({
  titleId,
  title,
  subtitle,
  weightInput,
  setWeightInput,
  weightUnit,
  setWeightUnit,
  priceInput,
  setPriceInput,
  priceLabel,
  cataloguePrice,
  available,
  locale,
  canOverridePrice,
  onCancel,
  onConfirm,
}: {
  titleId: string;
  title: string;
  subtitle: string;
  weightInput: string;
  setWeightInput: (v: string) => void;
  weightUnit: WeightUnit;
  setWeightUnit: (u: WeightUnit) => void;
  priceInput: string;
  setPriceInput: (v: string) => void;
  priceLabel: string;
  cataloguePrice: string | null;
  available: string;
  locale: Locale;
  canOverridePrice: boolean;
  onCancel: () => void;
  onConfirm: (kg: number, pricePerKg: number) => void;
}) {
  const t = useTranslations("billing.weighed");
  const weight = decimalInput(weightInput);
  const kg = weight === null ? null : toKg(weight, weightUnit);
  const price = priceInput === "" ? parseDecimal(cataloguePrice) : decimalInput(priceInput);
  const availableKg = parseDecimal(available);
  const weightValid = kg !== null && kg > 0 && kg <= availableKg;
  const priceValid = price !== null && price >= 0;
  const overrideUsed =
    price !== null && cataloguePrice != null && Math.abs(price - parseDecimal(cataloguePrice)) > 0.0001;
  const allowed = !overrideUsed || canOverridePrice;
  const valid = weightValid && priceValid && allowed;
  return (
    <BillingDialog titleId={titleId} dismiss={onCancel}>
      <div className="w-full max-w-md rounded-2xl bg-[var(--color-card)] p-5 shadow-xl">
        <div className="flex items-start justify-between">
          <div>
            <h2 id={titleId} className="text-lg font-bold">{title}</h2>
            <p className="text-sm text-[var(--color-muted-foreground)]">{subtitle}</p>
          </div>
          <button
            type="button"
            aria-label={t("cancel")}
            onClick={onCancel}
            className="grid size-11 shrink-0 cursor-pointer place-items-center rounded-lg hover:bg-[var(--color-muted)]"
          >
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        </div>
        <div className="mt-4">
          <WeightFields
            weightInput={weightInput}
            setWeightInput={setWeightInput}
            weightUnit={weightUnit}
            setWeightUnit={setWeightUnit}
            priceInput={priceInput}
            setPriceInput={setPriceInput}
            priceLabel={priceLabel}
            defaultPrice={parseDecimal(cataloguePrice)}
            locale={locale}
          />
        </div>
        {kg !== null && kg > availableKg && (
          <p className="mt-2 text-sm text-red-700" role="alert" data-testid="weight-insufficient">
            {t("insufficient")} · {t("stockAfter", { qty: formatKg(Math.max(0, availableKg - (kg ?? 0))) })}
          </p>
        )}
        {overrideUsed && !canOverridePrice && (
          <p className="mt-2 text-sm text-red-700" role="alert" data-testid="override-denied">
            {t("priceOverrideRequired")}
          </p>
        )}
        {price === parseDecimal(cataloguePrice) && (
          <p className="mt-2 text-xs text-[var(--color-muted-foreground)]">
            {t("cataloguePrice", { price: formatBDT(cataloguePrice, locale) })}
          </p>
        )}
        <div className="mt-5 grid grid-cols-2 gap-2">
          <button type="button" onClick={onCancel} className={secondaryButton}>
            {t("cancel")}
          </button>
          <button
            type="button"
            disabled={!valid}
            onClick={() => kg !== null && price !== null && onConfirm(kg, price)}
            className={primaryButton}
            data-testid="add-weighed"
          >
            {t("add")}
          </button>
        </div>
      </div>
    </BillingDialog>
  );
}
