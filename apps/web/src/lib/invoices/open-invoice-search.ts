// Fortknox: the picker half of Accounted's src/lib/invoices/open-invoice-search.ts (invoicing.api.25); the paste half
// comes with MatchAllocationDialog (banking.delta.05). The queries are GET /transactions/open-invoices and
// /transactions/open-supplier-invoices, which merge the number and name hits themselves.

import {
  fetchOpenInvoices,
  fetchOpenSupplierInvoices,
  fetchPaidInvoiceIds,
  fetchPaidSupplierInvoiceIds,
  type PageRead,
} from "@/lib/transactions/page-reads";

/** Rows one picker request returns, with or without a search term. */
export const PICKER_LIMIT = 200;

export type OpenInvoiceKind = "customer" | "supplier";

interface MatchRow {
  id: string;
  invoice_date: string | null;
  status: string;
}

export interface OpenInvoicesForMatch<T> {
  rows: T[];
  /** The request came back full: older rows exist past PICKER_LIMIT. */
  capped: boolean;
}

async function rowsOf<T>(read: Promise<PageRead<T[]>>): Promise<T[]> {
  const { data, error } = await read;
  if (error) throw new Error(error.message);
  return data ?? [];
}

/**
 * The open invoices of one direction a bank transaction can be matched to,
 * for a search term ('' for the newest), with the status-leak guard applied:
 * a row whose status still says it is unpaid ('sent'/'overdue', or
 * 'registered'/'approved'/'overdue' for a supplier invoice) but that already
 * has a payment voucher is hidden, since the status was never moved on.
 * Partially paid rows pass: they may take more payments. Mirrors the
 * server-side filter the automatic matcher applies (findMatchingInvoices).
 */
export async function loadOpenInvoicesForMatch<T extends MatchRow>(
  kind: OpenInvoiceKind,
  term: string,
): Promise<OpenInvoicesForMatch<T>> {
  const opts = { order: "invoice_date", limit: PICKER_LIMIT, term } as const;
  const all = await rowsOf(
    kind === "customer"
      ? fetchOpenInvoices<T>(opts)
      : fetchOpenSupplierInvoices<T>(opts),
  );
  const capped = all.length >= PICKER_LIMIT;
  const fullIds = all
    .filter((inv) => inv.status !== "partially_paid")
    .map((inv) => inv.id);
  if (fullIds.length === 0) return { rows: all, capped };
  const paid = new Set(
    kind === "customer"
      ? (await rowsOf(fetchPaidInvoiceIds(fullIds))).map((r) => r.invoice_id)
      : (await rowsOf(fetchPaidSupplierInvoiceIds(fullIds))).map(
          (r) => r.supplier_invoice_id,
        ),
  );
  return { rows: all.filter((inv) => !paid.has(inv.id)), capped };
}
