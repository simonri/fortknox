import type { PurchaseCategoryProposal } from "@/lib/categories/propose-purchase-category";

/**
 * Stub of the InboxPurchaseCategory type from Accounted's src/lib/categories/inbox-purchase-category.ts
 * (purchasing.api.07): what an inbox read answers as purchase_category. The enrichment itself is the API's;
 * purchasing replaces this file with the port.
 */
export interface InboxPurchaseCategory extends PurchaseCategoryProposal {
  /** The taxonomy version the code belongs to (PURCHASE_CATEGORY_VERSION, 'pc-2026-10' at the pin). */
  version: string;
}
