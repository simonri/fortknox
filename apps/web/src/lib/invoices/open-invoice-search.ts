// Fortknox: web copy of Accounted's src/lib/invoices/open-invoice-search.ts (invoicing.api.25). The queries are GET
// /transactions/open-invoices and /transactions/open-supplier-invoices, which merge the number and name hits
// themselves, and POST /transactions/invoices-for-paste, which reads the open set and the named invoices outside it.

import {
  fetchInvoicesForPaste,
  fetchOpenInvoices,
  fetchOpenSupplierInvoices,
  fetchPaidInvoiceIds,
  fetchPaidSupplierInvoiceIds,
  type PageRead,
} from "@/lib/transactions/page-reads";
import {
  closedLookupNumbers,
  type PastedReference,
  type PasteInvoice,
  type PasteInvoiceState,
  resolvePastedReferences,
} from "./invoice-number-paste";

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
  const opts = { limit: PICKER_LIMIT, term };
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
  const paid = await idsWithPaymentVoucher(kind, fullIds);
  return { rows: all.filter((inv) => !paid.has(inv.id)), capped };
}

/**
 * The status-leak guard: which of these invoices, though their status says
 * unpaid, already have a payment voucher. The ids travel in a POST body.
 */
async function idsWithPaymentVoucher(
  kind: OpenInvoiceKind,
  ids: string[],
): Promise<Set<string>> {
  return new Set(
    kind === "customer"
      ? (await rowsOf(fetchPaidInvoiceIds(ids))).map((r) => r.invoice_id)
      : (await rowsOf(fetchPaidSupplierInvoiceIds(ids))).map(
          (r) => r.supplier_invoice_id,
        ),
  );
}

/** An invoice a pasted list of numbers can name, with what the batch dialog shows of it. */
export interface PasteLookupInvoice extends PasteInvoice {
  /** The number shown in the dialog (a supplier invoice without one shows its LF arrival number). */
  label: string;
  counterpartyName: string | null;
  status: string;
  total: number;
  exchangeRate: number | null;
  dueDate: string;
  invoiceDate: string | null;
}

export interface InvoicesForPaste {
  invoices: PasteLookupInvoice[];
  /** The company has more open invoices than one paste reads: some may be missing. */
  capped: boolean;
}

/** Open invoices one paste reads: far above any company's open ledger, a bound on a runaway read. */
export const PASTE_OPEN_INVOICES_MAX = 20_000;

interface CustomerPasteRow {
  id: string;
  invoice_number: string | null;
  status: string;
  total: number | null;
  remaining_amount: number | null;
  currency: string | null;
  exchange_rate: number | null;
  due_date: string | null;
  invoice_date: string | null;
  customer: { name: string | null } | null;
}

interface SupplierPasteRow {
  id: string;
  supplier_invoice_number: string | null;
  payment_reference: string | null;
  arrival_number: number | null;
  status: string;
  total: number | null;
  remaining_amount: number | null;
  currency: string | null;
  exchange_rate: number | null;
  due_date: string | null;
  invoice_date: string | null;
  supplier: { name: string | null } | null;
}

/** A row outside the open set: paid when its money is in, otherwise not open (draft, credited, cancelled, proforma). */
function closedState(row: {
  status: string;
  remaining_amount: number | null;
}): PasteInvoiceState {
  return row.status === "paid" || Number(row.remaining_amount ?? 0) <= 0
    ? "paid"
    : "not_open";
}

function customerPasteInvoice(
  row: CustomerPasteRow,
  state: PasteInvoiceState,
): PasteLookupInvoice {
  return {
    id: row.id,
    number: row.invoice_number,
    state,
    currency: row.currency,
    remaining: Number(row.remaining_amount ?? row.total ?? 0),
    label: row.invoice_number ?? row.id.slice(0, 8),
    counterpartyName: row.customer?.name ?? null,
    status: row.status,
    total: Number(row.total ?? 0),
    exchangeRate: row.exchange_rate != null ? Number(row.exchange_rate) : null,
    dueDate: row.due_date ?? "",
    invoiceDate: row.invoice_date,
  };
}

function supplierPasteInvoice(
  row: SupplierPasteRow,
  state: PasteInvoiceState,
): PasteLookupInvoice {
  return {
    id: row.id,
    number: row.supplier_invoice_number,
    paymentReference: row.payment_reference,
    state,
    currency: row.currency,
    remaining: Number(row.remaining_amount ?? row.total ?? 0),
    label: row.supplier_invoice_number ?? `LF-${row.arrival_number}`,
    counterpartyName: row.supplier?.name ?? null,
    status: row.status,
    total: Number(row.total ?? 0),
    exchangeRate: row.exchange_rate != null ? Number(row.exchange_rate) : null,
    dueDate: row.due_date ?? "",
    invoiceDate: row.invoice_date,
  };
}

/**
 * The invoices a pasted list of numbers is resolved against
 * (lib/invoices/invoice-number-paste): every open invoice of the direction,
 * with the guards the picker applies, read whole (an open ledger is at most
 * about a thousand rows), so an OCR or a number a spreadsheet stripped of its
 * leading zeros still resolves; plus the invoices outside that set whose
 * number the paste names, so a paid one is reported as paid and is never
 * confused with an open one. Last, the status-leak guard of
 * loadOpenInvoicesForMatch on the open invoices the paste names: one whose
 * status still says unpaid but has a payment voucher counts as paid.
 */
export async function loadInvoicesForPaste(
  kind: OpenInvoiceKind,
  references: readonly PastedReference[],
): Promise<InvoicesForPaste> {
  const numbers = closedLookupNumbers(references, kind);
  const { data, error } = await fetchInvoicesForPaste<
    CustomerPasteRow | SupplierPasteRow
  >(kind, numbers);
  if (error || !data) throw new Error(error?.message);
  const capped = data.open.length >= PASTE_OPEN_INVOICES_MAX;
  const pasteInvoice = (
    row: CustomerPasteRow | SupplierPasteRow,
    state: PasteInvoiceState,
  ) =>
    "invoice_number" in row
      ? customerPasteInvoice(row, state)
      : supplierPasteInvoice(row, state);
  let invoices = [
    ...data.open.map((row) => pasteInvoice(row, "open")),
    ...data.closed.map((row) => pasteInvoice(row, closedState(row))),
  ];

  const named = resolvePastedReferences(references, invoices, kind);
  const guardIds = new Set<string>();
  for (const resolution of named) {
    if (resolution.kind !== "one") continue;
    const invoice = resolution.invoice;
    if (invoice.state === "open" && invoice.status !== "partially_paid")
      guardIds.add(invoice.id);
  }
  if (guardIds.size > 0) {
    const paid = await idsWithPaymentVoucher(kind, [...guardIds]);
    invoices = invoices.map((invoice) =>
      paid.has(invoice.id) ? { ...invoice, state: "paid" as const } : invoice,
    );
  }
  return { invoices, capped };
}
