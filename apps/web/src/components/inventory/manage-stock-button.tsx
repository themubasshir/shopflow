"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { Boxes } from "lucide-react";
import { useRouter } from "@/i18n/navigation";
import { secondaryButton } from "@/components/ui/pos-form";
import { ManageStockDialog } from "./manage-stock-dialog";
import type { ProductOut, ShopIdentity } from "@/types";

/**
 * Row-level "Manage stock" trigger for the inventory table.
 *
 * The inventory list is server-rendered, so this thin client component owns the
 * dialog state and refreshes the server data after a successful write.
 */
export function ManageStockButton({
  product,
  shop,
}: {
  product: ProductOut;
  shop: ShopIdentity | null;
}) {
  const t = useTranslations("products");
  const router = useRouter();
  const [open, setOpen] = useState(false);

  return (
    <>
      <button
        type="button"
        className={secondaryButton}
        onClick={() => setOpen(true)}
        aria-label={t("manageStock")}
        title={t("manageStock")}
      >
        <Boxes size={15} aria-hidden="true" />
      </button>
      {open && (
        <ManageStockDialog
          product={product}
          shop={shop}
          onClose={() => setOpen(false)}
          onSaved={() => router.refresh()}
        />
      )}
    </>
  );
}
