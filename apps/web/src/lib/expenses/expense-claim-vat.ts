import { markPortStub } from "@/lib/port-stub";
import { swedishVatNumberAbroad } from "@/lib/vat/seller-country";
import { normalizeVatNumber } from "@/lib/vat/vat-number";
import type { CreateJournalEntryLineInput } from "@/types";

/**
 * Stub of Accounted's src/lib/expenses/expense-claim-vat.ts (purchasing.api.07), for RegisterExpenseDialog. The
 * answers, their routing and the receipt's own answer (EXPENSE_VAT_CASES, reverseChargeForVatCase,
 * expenseVatCasesForReceipt, vatCaseFromReceipt and its vatNumberCountry) are copied with their TS bodies, over the
 * web copies of lib/vat/vat-number and lib/vat/seller-country. expenseClaimReverseChargeLines reads the account's
 * momskod rule and vat-entries' reverse-charge producer (lib/bookkeeping/voucher-line-vat-code, vat-entries), which
 * are not ported, so it answers null (markPortStub): the dialog then shows its account refusal and keeps Bokför
 * blocked for a reverse-charge answer. purchasing replaces this file with the port.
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
  markPortStub(`${SOURCE}:expenseClaimReverseChargeLines`);
  return null;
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

/**
 * The answer a receipt gives by itself, or null when it gives none. Only VAT
 * the receipt shows decides, and only when the seller's VAT number agrees
 * with the currency: SEK moms is Swedish, VAT in another currency is foreign
 * and booked as cost. SEK moms beside a foreign VAT number, or foreign-currency
 * VAT beside a Swedish one (a Swedish seller billing in euro, or the buyer's
 * own number read as the seller's), is asked. So is SEK moms beside a Swedish
 * VAT number and an address abroad (lib/vat/seller-country.ts
 * swedishVatNumberAbroad): whether that seller is established in Sweden for
 * the sale decides whose VAT it is. So is a receipt without VAT, or
 * whose VAT was not read: it may be a Swedish purchase without moms, a meal
 * abroad or a service under omvänd skattskyldighet, and neither the currency
 * nor the amount tells them apart.
 */
export function vatCaseFromReceipt(receipt: {
  currency: string;
  vatAmount: number | null | undefined;
  sellerVatNumber?: string | null;
  sellerAddress?: string | null;
}): ExpenseVatCase | null {
  if (receipt.vatAmount == null || !(receipt.vatAmount > 0)) return null;
  const country = vatNumberCountry(receipt.sellerVatNumber);
  if (receipt.currency.toUpperCase() === "SEK") {
    if (country !== null && country !== "SE") return null;
    return swedishVatNumberAbroad({
      vatNumber: receipt.sellerVatNumber,
      address: receipt.sellerAddress,
    })
      ? null
      : "domestic";
  }
  return country === "SE" ? null : "abroad";
}

/** The country prefix of a VAT number, or null when it has none. */
function vatNumberCountry(vatNumber: string | null | undefined): string | null {
  const prefix = normalizeVatNumber(vatNumber ?? "").slice(0, 2);
  return /^[A-Z]{2}$/.test(prefix) ? prefix : null;
}
