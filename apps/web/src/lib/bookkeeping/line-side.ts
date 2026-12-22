/**
 * Copy of Accounted's src/lib/bookkeeping/line-side.ts (bookkeeping; the server port is
 * services/api/src/api/bookkeeping/line_side.py), copied by parties.web.03 for SupplierInvoiceReviewContent.
 * amountInCurrencyToStore and buildStornoLines have no web caller and live only in the server port.
 *
 * Signed amount → one-sided journal line amounts.
 *
 * A journal line carries exactly one side: `debit_amount` OR `credit_amount`,
 * both non-negative (enforced by `journal_entry_lines_amounts_non_negative`
 * and by the engine before any write). Producers that aggregate user rows
 * (supplier-invoice items, invoice items) can legitimately net below zero: a
 * rabatt row, an öresavrundning row on 3740, a negative correction row. That
 * sign must flip the SIDE of the line, never the sign of the amount: a
 * `debit_amount: -0.25` balances arithmetically, so no trigger fires, but
 * every reader (verifikat page, SIE export, kontoutdrag) hides or misreads it
 * (issue: "Kto 3740 visar noll, och Debit/Kredit summerar inte").
 */

import { roundOre } from "@/lib/money";

export interface LineSides {
  debit_amount: number;
  credit_amount: number;
}

/**
 * Natural-debit amount (expense, asset, receivable): positive books as debit,
 * negative books as credit of the absolute value.
 */
export function debitNatural(amount: number): LineSides {
  const rounded = roundOre(amount);
  if (rounded < 0) return { debit_amount: 0, credit_amount: -rounded };
  return { debit_amount: rounded, credit_amount: 0 };
}

/**
 * Natural-credit amount (revenue, liability, output VAT): positive books as
 * credit, negative books as debit of the absolute value.
 */
export function creditNatural(amount: number): LineSides {
  const rounded = roundOre(amount);
  if (rounded < 0) return { debit_amount: -rounded, credit_amount: 0 };
  return { debit_amount: 0, credit_amount: rounded };
}
