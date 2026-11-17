/**
 * Oracle for banking.api.02's early port of src/lib/transactions/link-journal-entry.ts: the invoice ledger update
 * linkTransactionToJournalEntry computes in doubles once a same-currency bank line is linked to an open invoice. The
 * statements are the function's own, copied verbatim (newPaidAmount, currentRemaining, newRemaining, isFullyPaid,
 * newStatus, and the invoice.paid event's paymentAmount), with roundOre imported from Accounted. The invoice and
 * transaction reads become arguments. Results are raw numbers, so -0 is compared.
 * Recorded by docs/port/tools/parity/record_banking_link_journal_entry.py.
 */

import { roundOre } from "@/lib/money";

type FetchedInvoice = {
  total: number;
  paid_amount: number | null;
  remaining_amount: number | null;
};

export function invoiceLedgerUpdate(
  txAmount: number,
  paidAmountIn: number | null,
  remainingAmountIn: number | null,
  total: number,
): unknown {
  const transaction = { amount: txAmount };
  const invoice: FetchedInvoice = {
    total,
    paid_amount: paidAmountIn,
    remaining_amount: remainingAmountIn,
  };

  const paidAmount = transaction.amount as number;
  const newPaidAmount =
    Math.round(((invoice.paid_amount || 0) + paidAmount) * 100) / 100;
  const currentRemaining =
    invoice.remaining_amount ?? invoice.total - (invoice.paid_amount || 0);
  const newRemaining = Math.max(
    0,
    Math.round((currentRemaining - paidAmount) * 100) / 100,
  );
  const isFullyPaid = newRemaining <= 0;
  const newStatus = isFullyPaid ? "paid" : "partially_paid";

  return {
    newPaidAmount,
    newRemaining,
    isFullyPaid,
    newStatus,
    paymentAmount: roundOre(newPaidAmount - (invoice.paid_amount ?? 0)),
  };
}
