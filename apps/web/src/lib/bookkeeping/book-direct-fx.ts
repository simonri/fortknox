import { resolveSekAmountOrNull } from "@/lib/bookkeeping/currency-utils";
import { equalOre, roundOre } from "@/lib/money";

/**
 * Stub of bookDirectDocumentCurrency, bankRowSekAmount and bookDirectFxRefusal from Accounted's
 * src/lib/bookkeeping/book-direct-prefill.ts (bookkeeping.api.02, whose port is
 * apps/web/src/lib/bookkeeping/book-direct-prefill.ts at the previous pin), with their TS bodies, for
 * BookDirectlyDialog and the underlag bank candidates. bankRowSekAmount reads the previous pin's
 * resolveSekAmountOrNull until ledger brings currency-utils.ts to the pin. bookkeeping brings book-direct-prefill.ts
 * to the pin (with the prefill no longer seeding a foreign total), exports these from it and deletes this file.
 *
 * A foreign-currency document has no kronor amount of its own (crm#1146).
 * Typing kronor is a real way of booking (a receipt somebody paid privately,
 * credited to 2893 or 2820, has no bank row), so the absence of a bank row is
 * not refused. What is refused is the bug's own signature, a line that
 * carries the document's foreign total as if it were kronor
 * (`bookDirectFxRefusal`).
 */

/** The part of an extraction the foreign-currency rule reads: currency and total. */
type ExtractedUnderlag =
  | {
      invoice?: { currency?: string | null } | null;
      totals?: { total?: number | null } | null;
    }
  | null
  | undefined;

/**
 * The underlag's currency, for the dialog and the route alike: a missing or
 * blank currency is SEK, and 'sek' / 'Sek' match SEK. Any other code is a
 * foreign document.
 */
export function bookDirectDocumentCurrency(
  extracted: ExtractedUnderlag,
): string {
  const raw = extracted?.invoice?.currency;
  return (typeof raw === "string" ? raw.trim().toUpperCase() : "") || "SEK";
}

/** What a bank row says about its own kronor value. */
export interface BookDirectBankRow {
  amount: number;
  amount_sek?: number | null;
  currency?: string | null;
  exchange_rate?: number | null;
}

/**
 * The bank row's signed kronor amount, or null for a foreign row with neither
 * a stored SEK value nor a rate. Never the raw foreign number.
 */
export function bankRowSekAmount(row: BookDirectBankRow): number | null {
  return resolveSekAmountOrNull(
    row.amount,
    row.amount_sek,
    row.currency,
    row.exchange_rate,
  );
}

/** Positive öre, or null when the figure cannot be a canonical total or a VAT amount. */
function positiveOre(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0)
    return null;
  const rounded = roundOre(value);
  if (!Number.isFinite(rounded) || rounded <= 0) return null;
  return rounded;
}

/**
 * Why these lines cannot be booked for a foreign-currency underlag, or null
 * when they can. A SEK document always answers null: its own total is kronor.
 *
 *   bank_row_without_sek  the picked bank row is foreign too and has no SEK
 *                         value, so it supplies no kronor amount
 *   face_amount           a line carries the document's foreign total, to the
 *                         öre, as its kronor amount: the 100 EUR booked as
 *                         100 kr
 *
 * Only the foreign total itself is refused. Kronor typed by hand pass, with
 * or without a bank row. A document with no extracted total cannot be
 * compared and is not checked. And when the picked bank row's own kronor
 * amount is that same figure, the figure is kronor (a currency read wrongly
 * off the receipt, or a rate of exactly one) and is let through.
 */
export type BookDirectFxRefusal = "face_amount" | "bank_row_without_sek";

export function bookDirectFxRefusal(
  extracted: ExtractedUnderlag,
  bankRow: BookDirectBankRow | null,
  lines: ReadonlyArray<{ debit_amount?: number; credit_amount?: number }>,
): BookDirectFxRefusal | null {
  if (bookDirectDocumentCurrency(extracted) === "SEK") return null;
  const bankRowSek = bankRow ? bankRowSekAmount(bankRow) : null;
  if (bankRow && bankRowSek === null) return "bank_row_without_sek";

  const total = extracted?.totals?.total;
  const faceAmount =
    typeof total === "number" ? positiveOre(Math.abs(total)) : null;
  if (faceAmount === null) return null;
  if (bankRowSek !== null && equalOre(Math.abs(bankRowSek), faceAmount))
    return null;

  const carriesFaceAmount = lines.some(
    (line) =>
      equalOre(line.debit_amount ?? 0, faceAmount) ||
      equalOre(line.credit_amount ?? 0, faceAmount),
  );
  return carriesFaceAmount ? "face_amount" : null;
}
