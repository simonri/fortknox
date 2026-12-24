import type { PurchaseCategoryCode } from "./purchase-categories";

/**
 * A purchase category proposal as the inbox reads it: the types of Accounted's
 * src/lib/categories/propose-purchase-category.ts. The proposing is
 * services/api/src/api/supplier_invoices/propose_purchase_category.py.
 */
export type PurchaseCategorySource =
  | "person"
  | "instruction"
  | "counterparty"
  | "account"
  | "merchant_category"
  | "lines";

/** How much the proposal rests on, in the words the inbox shows. */
export type PurchaseCategoryLevel = "Ditt val" | "Stark" | "Trolig";

export interface PurchaseCategoryProposal {
  code: PurchaseCategoryCode;
  source: PurchaseCategorySource;
  level: PurchaseCategoryLevel;
}

export interface PurchaseCategoryAlternative {
  code: PurchaseCategoryCode;
  source: PurchaseCategorySource;
}
