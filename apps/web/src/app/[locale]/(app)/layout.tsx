import { redirect } from "@/i18n/navigation";
import { AppShell } from "@/components/layout/app-shell";
import { verifySession } from "@/lib/session";
import { api } from "@/lib/api";
import type { Locale } from "@/i18n/config";

export const dynamic = "force-dynamic";

/**
 * Protected group layout. `verifySession()` is the auth gate — when there is no
 * valid session it returns null and we bounce to the localized /login before
 * any protected page renders. On success we hand the resolved user (`me`) and
 * the shop's own configured identity to the shell so the sidebar can filter nav
 * by permission, show the real shop name, and label a demo dataset as such.
 */
export default async function AppGroupLayout({
  children,
  params,
}: {
  children: React.ReactNode;
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  const session = await verifySession();
  if (!session) {
    redirect({ href: "/login", locale: locale as Locale });
  }

  // Shop identity is cosmetic: a transient API failure must not break the
  // shell, so it degrades to the localized product name instead.
  const shop = await api.shop().catch(() => null);

  return (
    <AppShell locale={locale as Locale} me={session!.me} shop={shop}>
      {children}
    </AppShell>
  );
}
