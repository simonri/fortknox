/**
 * The invoice detail and edit pages' browser reads that ran through supabase-js in Accounted (invoicing.web.01). Each resolves the `{ data, error }` pair the PostgREST query resolved
 * to, so the ported pages keep their branches; the API scopes them to the active company as RLS scoped them to the
 * caller's companies (api.invoices.detail_reads).
 *
 * - fetchInvoiceWithRelations: `invoices.select('*, customer:customers(*), items:invoice_items(*)').eq('id').single()`.
 * - fetchInvoiceReminderHistory: invoice_reminders' history columns of the sent reminders, newest first.
 * - fetchInvoicePaymentRows: invoice_payments with `journal_entries(voucher_series, voucher_number)`, oldest first.
 * - fetchInvoicePayoutItems: rot_rut_payout_request_items with `request:rot_rut_payout_requests(...)`.
 * - fetchInvoicePaymentVouchers: lib/invoices/payment-history-gap's fetch, null when the lookup failed.
 * - fetchCreditNoteBookedOre: the reads of lib/invoices/credit-note-booked-ore, answered by the API's one definition.
 * - fetchInvoiceRelatedDocuments: the deferred related-document reads in one request, each null (or empty) on its own.
 *
 * A network failure or a non-2xx answer resolves with `error` set, as supabase-js resolved (never rejected).
 */
import type { InvoiceWithRelations } from "@/components/invoices/types";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { PaymentVoucherRef } from "@/lib/invoices/payment-history-gap";
import type { Invoice } from "@/types";

export interface DetailReadError {
  message: string;
  /** The HTTP status of a refused read (404: no such row); absent when the request never got an answer. */
  status?: number;
}

export interface DetailRead<T> {
  data: T | null;
  error: DetailReadError | null;
}

function errorMessage(body: unknown, status: number): string {
  const error = (body as { error?: unknown } | null)?.error;
  if (typeof error === "string") return error;
  if (
    error &&
    typeof error === "object" &&
    typeof (error as { message?: unknown }).message === "string"
  ) {
    return (error as { message: string }).message;
  }
  return `HTTP ${status}`;
}

async function dataRead<T>(path: string): Promise<DetailRead<T>> {
  try {
    const res = await apiFetch(path, { method: "GET" });
    const body = (await res.json().catch(() => null)) as { data?: T } | null;
    if (!res.ok || !body) {
      return {
        data: null,
        error: { message: errorMessage(body, res.status), status: res.status },
      };
    }
    return { data: body.data ?? null, error: null };
  } catch (e) {
    return {
      data: null,
      error: { message: e instanceof Error ? e.message : String(e) },
    };
  }
}

const invoicePath = (id: string) => `/invoices/${encodeURIComponent(id)}`;

export function fetchInvoiceWithRelations(
  id: string,
): Promise<DetailRead<InvoiceWithRelations>> {
  return dataRead<InvoiceWithRelations>(invoicePath(id));
}

export interface ReminderHistoryRow {
  id: string;
  reminder_level: number;
  sent_at: string;
  email_to: string;
  response_type: string | null;
  response_note: string | null;
}

export function fetchInvoiceReminderHistory(
  id: string,
): Promise<DetailRead<ReminderHistoryRow[]>> {
  return dataRead<ReminderHistoryRow[]>(`${invoicePath(id)}/reminders`);
}

export interface InvoicePaymentRow {
  id: string;
  payment_date: string;
  amount: number;
  currency: string;
  journal_entry_id: string | null;
  source: string | null;
  journal_entries: {
    voucher_series: string | null;
    voucher_number: number | null;
  } | null;
}

export function fetchInvoicePaymentRows(
  id: string,
): Promise<DetailRead<InvoicePaymentRow[]>> {
  return dataRead<InvoicePaymentRow[]>(`${invoicePath(id)}/payments`);
}

export interface InvoicePayoutItemRow {
  id: string;
  requested_amount: number;
  decided_amount: number | null;
  request: {
    status: string;
    name: string;
    created_at: string;
    submitted_at: string | null;
    decided_at: string | null;
  } | null;
}

export function fetchInvoicePayoutItems(
  id: string,
): Promise<DetailRead<InvoicePayoutItemRow[]>> {
  return dataRead<InvoicePayoutItemRow[]>(
    `${invoicePath(id)}/rot-rut-payout-items`,
  );
}

/** Posted payment vouchers keyed on the invoice; null when the lookup failed (unknown never reads as "none"). */
export async function fetchInvoicePaymentVouchers(
  id: string,
): Promise<PaymentVoucherRef[] | null> {
  const { data, error } = await dataRead<PaymentVoucherRef[]>(
    `${invoicePath(id)}/payment-vouchers`,
  );
  return error ? null : (data ?? []);
}

/** The öresavrundning a credit note's own verifikat booked, in kronor. */
export function fetchCreditNoteBookedOre(
  id: string,
): Promise<DetailRead<{ booked_ore: number }>> {
  return dataRead<{ booked_ore: number }>(`${invoicePath(id)}/booked-ore`);
}

export interface InvoiceRelatedDocuments {
  credit_note: Pick<Invoice, "id" | "invoice_number" | "status"> | null;
  /** The credit note whose credit was undone (Ångra kreditering). */
  undone_credit_note: Pick<Invoice, "id" | "invoice_number" | "status"> | null;
  original_invoice: Pick<
    Invoice,
    | "id"
    | "invoice_number"
    | "status"
    | "journal_entry_id"
    | "paid_at"
    | "paid_amount"
    | "total"
  > | null;
  converted_from: Pick<
    Invoice,
    "id" | "invoice_number" | "document_type"
  > | null;
  /** The live invoices made from a quote, newest first. */
  quote_invoices: Array<
    Pick<Invoice, "id" | "invoice_number" | "status"> & {
      subtotal: number | null;
    }
  >;
  quote_order: { id: string; order_number: string | null } | null;
  /** The verifikat behind an invoice registered from the books. */
  registration_voucher: {
    voucher_series: string | null;
    voucher_number: number | null;
  } | null;
}

export function fetchInvoiceRelatedDocuments(
  id: string,
): Promise<DetailRead<InvoiceRelatedDocuments>> {
  return dataRead<InvoiceRelatedDocuments>(`${invoicePath(id)}/related`);
}
