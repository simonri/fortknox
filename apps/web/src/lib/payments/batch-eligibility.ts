// Web copy of Accounted's src/lib/payments/batch-eligibility.ts at f55bc8614 (purchasing.delta.02). Only the statuses; the rules
// are the server's (services/api/src/api/transactions/payments/batch_eligibility.py).

/**
 * Statuses a payment instruction may be created for: exactly the set the
 * mark-paid route accepts, so the batch can never contain an invoice the
 * settlement path would refuse.
 */
export const PAYABLE_SUPPLIER_INVOICE_STATUSES = [
  "registered",
  "approved",
  "partially_paid",
  "overdue",
] as const;
