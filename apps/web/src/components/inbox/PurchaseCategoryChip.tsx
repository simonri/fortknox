"use client";

import type { ReactNode } from "react";
import type { InboxPurchaseCategory } from "@/lib/categories/inbox-purchase-category";
import type { PurchaseCategoryAlternative } from "@/lib/categories/propose-purchase-category";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of PurchaseCategoryChip from Accounted's src/components/inbox/PurchaseCategoryChip.tsx (purchasing.web.05),
 * with its props. The chip and its picker dialog read the purchase-category taxonomy and write the person's choice
 * through routes purchasing has not ported, and the Underlag rail mounts it for every purchase it shows, so the stub
 * renders nothing and marks itself instead of throwing. purchasing replaces this file with the port.
 */
export function PurchaseCategoryChip(_props: {
  itemId: string;
  value: InboxPurchaseCategory | null | undefined;
  locked?: boolean;
  supplierName?: string | null;
  onChange?: (next: InboxPurchaseCategory | null) => void;
  label?: ReactNode | null;
  alternatives?: readonly PurchaseCategoryAlternative[] | null;
  prompt?: boolean;
}) {
  markPortStub(
    "src/components/inbox/PurchaseCategoryChip.tsx:PurchaseCategoryChip",
  );
  return null;
}
