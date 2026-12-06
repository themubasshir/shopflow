import { Receipt } from "lucide-react";
import { getTranslations } from "next-intl/server";
import { NavItem } from "./nav-item";
import { hasPermission } from "@/lib/session";
import type { Me } from "@/lib/session";
import type { Locale } from "@/i18n/config";
import { APP_VERSION } from "@/lib/app-version";
import type { ShopIdentity } from "@/types";

/**
 * Nav model. `permission` is the API permission required to see the item; when
 * omitted the item is part of the common set every signed-in user gets.
 */
const ITEMS: { key: string; href: string; permission?: string }[] = [
  { key: "dashboard", href: "" },
  { key: "billing", href: "/billing" },
  { key: "inventory", href: "/inventory" },
  { key: "products", href: "/products", permission: "catalog:write" },
  { key: "customers", href: "/customers" },
  { key: "loyalty", href: "/loyalty" },
  { key: "reports", href: "/reports", permission: "reports:read" },
  { key: "employees", href: "/employees", permission: "employees:manage" },
  { key: "counters", href: "/counters", permission: "counters:manage" },
  { key: "settings", href: "/settings" },
];

export async function Sidebar({
  locale,
  me,
  shop,
}: {
  locale: Locale;
  me: Me;
  shop: ShopIdentity | null;
}) {
  const t = await getTranslations({ locale, namespace: "nav" });
  const tApp = await getTranslations({ locale, namespace: "app" });

  const items = ITEMS.filter(
    (item) => !item.permission || hasPermission(me, item.permission),
  );

  // The shop's own name, not the product name — a production deployment must
  // never read as "ShopFlow demo data". Falls back to the product name only
  // when the identity call failed.
  const shopName = shop
    ? locale === "bn"
      ? shop.name_bn
      : shop.name_en
    : tApp("name");

  return (
    <aside
      className="fixed inset-y-0 left-0 z-40 hidden w-64 flex-col border-r border-[var(--color-border)] bg-[var(--color-card)] lg:flex"
      aria-label="Primary"
    >
      <div className="flex items-center gap-3 border-b border-[var(--color-border)] px-5 py-4">
        <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-[var(--color-primary)] text-white">
          <Receipt className="h-5 w-5" aria-hidden="true" />
        </div>
        <div className="min-w-0 leading-tight">
          <p className="truncate text-base font-bold text-[var(--color-ink)]">{shopName}</p>
          <p className="truncate text-xs text-[var(--color-muted-foreground)]">{tApp("tagline")}</p>
        </div>
      </div>
      <nav className="flex-1 space-y-1 overflow-y-auto px-3 py-4" aria-label="Main">
        {items.map((item) => (
          <NavItem
            key={item.key}
            href={item.href}
            icon={item.key}
            label={t(item.key)}
            locale={locale}
          />
        ))}
      </nav>
      <div className="border-t border-[var(--color-border)] px-4 py-3">
        {shop?.is_demo ? (
          <p className="text-xs text-[var(--color-muted-foreground)]">
            {tApp("demoBadge")} · {tApp("version", { version: APP_VERSION })}
          </p>
        ) : (
          <p className="text-xs text-[var(--color-muted-foreground)]">
            {tApp("version", { version: APP_VERSION })}
          </p>
        )}
      </div>
    </aside>
  );
}
