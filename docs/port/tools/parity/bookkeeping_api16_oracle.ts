/**
 * Oracle for bookkeeping.api.16 part 2: a voucher line's momskod as the server expands it and as the manual verifikat
 * form posts it, wrapped so a JSON case can drive them. Recorded by record_bookkeeping_api16_part2.py; nothing here is
 * Accounted code.
 */

import { chartVatTreatmentsOf } from "@/lib/bookkeeping/vat-entries";
import {
  expandVoucherLineVatCodes,
  groupVoucherLinesWithVatCodes,
  namesReverseChargeBasis,
  type VatCodedVoucherLine,
} from "@/lib/bookkeeping/voucher-line-vat-code";
import {
  booksPurchase,
  checkVoucherPlausibility,
  invoiceSettled,
  movesOnlyBetweenOwnAccounts,
  type PlausibilityLine,
  registersInvoice,
} from "@/lib/bookkeeping/voucher-plausibility";
import { getBoxForAccount } from "@/lib/vat/moms-box-mapping";

interface ChartRow {
  account_number: string;
  default_vat_treatment: string | null;
  default_vat_rate: number | string | null;
}

/** expandVoucherLineVatCodes over the configured class 4-6 rows, with the kontoplan names when given. */
export async function expandCase(
  lines: VatCodedVoucherLine[],
  rows: ChartRow[],
  names: Record<string, string> | null,
) {
  const chart = chartVatTreatmentsOf(
    rows.filter(
      (r) =>
        /^[4-6]/.test(r.account_number) && r.default_vat_treatment !== null,
    ),
  );
  return expandVoucherLineVatCodes(
    lines,
    async () => chart,
    names
      ? async (accounts) =>
          new Map(
            accounts.filter((a) => a in names).map((a) => [a, names[a] ?? ""]),
          )
      : undefined,
  );
}

/** What the form posts for the same lines with the same codes chosen in its menu, every other line switched off. */
export function formPostsCase(lines: VatCodedVoucherLine[], rows: ChartRow[]) {
  const byNumber = new Map(rows.map((r) => [r.account_number, r]));
  const form = lines.map((l) => ({
    account_number: l.account_number,
    debit_amount: l.debit_amount > 0 ? String(l.debit_amount) : "",
    credit_amount: l.credit_amount > 0 ? String(l.credit_amount) : "",
    line_description: l.line_description ?? "",
    vat_code: l.vat_code ?? null,
  }));
  return groupVoucherLinesWithVatCodes(form, (a) => byNumber.get(a))
    .flatMap((group) => [group.line, ...group.generated])
    .map((l) => [
      l.account_number,
      Number.parseFloat(l.debit_amount) || 0,
      Number.parseFloat(l.credit_amount) || 0,
      l.line_description || null,
    ]);
}

/** Every answer voucher-plausibility.ts gives about a verifikat's lines. */
export function plausibilityCase(lines: PlausibilityLine[]) {
  return {
    warnings: checkVoucherPlausibility(lines),
    booksPurchase: booksPurchase(lines),
    movesOnly: movesOnlyBetweenOwnAccounts(lines),
    settled: invoiceSettled(lines),
    registersSupplier: registersInvoice(lines, "supplier"),
    registersCustomer: registersInvoice(lines, "customer"),
  };
}

export function basisNameCase(name: string) {
  return namesReverseChargeBasis(name);
}

/** getBoxForAccount over the whole table and a few accounts outside it. */
export function boxOfCase(account: string) {
  return getBoxForAccount(account) ?? null;
}
