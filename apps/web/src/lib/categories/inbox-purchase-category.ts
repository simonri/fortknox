import type { PurchaseCategoryProposal } from "./propose-purchase-category";
import type { PURCHASE_CATEGORY_VERSION } from "./purchase-categories";

/**
 * What an inbox read answers as purchase_category: the type of Accounted's src/lib/categories/inbox-purchase-category.ts.
 * The enrichment is services/api/src/api/supplier_invoices/inbox_purchase_category.py.
 */
export interface InboxPurchaseCategory extends PurchaseCategoryProposal {
  /** The taxonomy version the code belongs to. */
  version: typeof PURCHASE_CATEGORY_VERSION;
}
