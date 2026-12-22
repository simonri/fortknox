/**
 * Oracle for parties.api.01's inline TS with no Accounted export: GET /api/suppliers/[id]'s stats block
 * (src/app/api/suppliers/[id]/route.ts), copied as it is there, over the invoice rows PostgREST handed it (numeric
 * columns as JSON numbers, so doubles). Recorded by record_parties.py into parties/supplier_stats.expected.json.gz;
 * the Python port is api.suppliers.endpoints.supplier_stats (Decimal sums, roundOre).
 */

import { isMatchableSupplierInvoiceStatus } from "@/lib/bookkeeping/matchable-statuses";
import { roundOre } from "@/lib/money";

interface Invoice {
  status: string;
  total: number;
  remaining_amount: number | null;
  paid_amount: number | null;
  currency: string | null;
}

export function supplierStats(invoices: Invoice[]) {
  // Amounts are in each invoice's own currency, so a single sum across a
  // mixed-currency supplier would be meaningless: group per currency instead
  // (nearly every supplier has exactly one).
  const perCurrency = new Map<
    string,
    { total_outstanding: number; total_paid: number }
  >();
  for (const inv of invoices) {
    const currency = inv.currency || "SEK";
    const row = perCurrency.get(currency) ?? {
      total_outstanding: 0,
      total_paid: 0,
    };
    // What the supplier ledger reads as open: a reversed or disputed
    // invoice has a remainder nobody is asked to pay.
    if (isMatchableSupplierInvoiceStatus(inv.status)) {
      row.total_outstanding += inv.remaining_amount || 0;
    }
    row.total_paid += inv.paid_amount || 0;
    perCurrency.set(currency, row);
  }

  return {
    invoice_count: invoices.length,
    by_currency: [...perCurrency.entries()]
      .map(([currency, row]) => ({
        currency,
        total_outstanding: roundOre(row.total_outstanding),
        total_paid: roundOre(row.total_paid),
      }))
      .sort((a, b) => a.currency.localeCompare(b.currency)),
  };
}
