/**
 * Stub of the types the inbox reads from Accounted's src/lib/categories/propose-purchase-category.ts
 * (purchasing.api.07): a proposal's source and level, and an alternative. The code is typed as a string until
 * purchasing ports purchase-categories.ts (PurchaseCategoryCode) and replaces this file with the port.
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
  code: string;
  source: PurchaseCategorySource;
  level: PurchaseCategoryLevel;
}

export interface PurchaseCategoryAlternative {
  code: string;
  source: PurchaseCategorySource;
}
