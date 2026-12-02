import { PortStub } from "@/lib/port-stub";
import type { CreateJournalEntryLineInput } from "@/types";

/**
 * Stub of Accounted's src/lib/expenses/expense-claim-vat.ts (purchasing.api.07), for RegisterExpenseDialog. The
 * answers and their routing (EXPENSE_VAT_CASES, reverseChargeForVatCase, expenseVatCasesForReceipt) are copied with
 * their TS bodies; vatCaseFromReceipt and expenseClaimReverseChargeLines read the seller's VAT number and the
 * account's momskod rule (lib/vat/vat-number, lib/vat/seller-country, lib/bookkeeping/voucher-line-vat-code and
 * vat-entries' reverse-charge producer), which purchasing and vat have not ported, so they throw PortStub.
 * purchasing replaces this file with the port.
 */
const SOURCE = "src/lib/expenses/expense-claim-vat.ts";

/**
 * The omvänd-skattskyldighet purchases an utlägg books without custom lines:
 * a service from a seller in another EU country (ruta 21) or outside the EU
 * (ruta 22), the Utlägg form's Utomlands choice.
 */
export const EXPENSE_CLAIM_REVERSE_CHARGE_KINDS = [
  "eu_services",
  "non_eu_services",
] as const;

export type ExpenseClaimReverseCharge =
  (typeof EXPENSE_CLAIM_REVERSE_CHARGE_KINDS)[number];

/** The chart row the account's momskod rule reads (VoucherVatCodeAccountRow), typed by what a caller passes. */
export type VoucherVatCodeAccountRow = object;

export function expenseClaimReverseChargeLines(
  _base: number,
  _kind: ExpenseClaimReverseCharge,
  _expenseAccount: string,
  _row: VoucherVatCodeAccountRow | null | undefined,
): CreateJournalEntryLineInput[] | null {
  throw new PortStub(`${SOURCE}:expenseClaimReverseChargeLines`);
}

export type ExpenseVatCase =
  | "domestic"
  | "abroad"
  | "reverse_charge_eu"
  | "reverse_charge_non_eu";

export const EXPENSE_VAT_CASES: readonly ExpenseVatCase[] = [
  "domestic",
  "abroad",
  "reverse_charge_eu",
  "reverse_charge_non_eu",
];

export function reverseChargeForVatCase(
  vatCase: ExpenseVatCase,
): ExpenseClaimReverseCharge | undefined {
  if (vatCase === "reverse_charge_eu") return "eu_services";
  if (vatCase === "reverse_charge_non_eu") return "non_eu_services";
  return undefined;
}

/**
 * Merchant categories of a purchase bought where it is used: a meal, a ride,
 * a hotel night, parking, fuel or groceries. Abroad they are taxed where they
 * are performed or sold (ML 6 kap.), never by omvänd skattskyldighet here.
 */
const BOUGHT_ON_THE_SPOT: ReadonlySet<string> = new Set([
  "restaurant",
  "cafe",
  "taxi",
  "parking",
  "fuel",
  "grocery",
  "hotel",
]);

/**
 * The answers the dialog offers for a receipt. The extraction's merchant
 * category only routes the question, it never answers it: a receipt bought on
 * the spot is offered no reverse-charge answer.
 */
export function expenseVatCasesForReceipt(receipt: {
  merchantCategory?: string | null;
}): readonly ExpenseVatCase[] {
  return receipt.merchantCategory &&
    BOUGHT_ON_THE_SPOT.has(receipt.merchantCategory)
    ? ["domestic", "abroad"]
    : EXPENSE_VAT_CASES;
}

export function vatCaseFromReceipt(_receipt: {
  currency: string;
  vatAmount: number | null | undefined;
  sellerVatNumber?: string | null;
  sellerAddress?: string | null;
}): ExpenseVatCase | null {
  throw new PortStub(`${SOURCE}:vatCaseFromReceipt`);
}
