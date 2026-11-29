/**
 * The invoice and quote list page's browser read that ran through supabase-js in Accounted (invoicing.web.02):
 * fetchAllRows over `invoices.select('*, customer:customers(name), rot_rut_items:rot_rut_payout_request_items(request:
 * rot_rut_payout_requests(id, status, created_at)), deduction_lines:invoice_items(deduction_type)')`, the deduction-line
 * embed narrowed to lines that carry a kind, newest first (invoice_date, then id). GET /invoices/list-rows answers every
 * row of the active company (api.invoices.list_reads), so the paging and the id de-duplication fetchAllRows did
 * across PostgREST's row cap are the route's.
 *
 * Rejects when the read failed, as fetchAllRows threw.
 */
import { apiFetch } from "@/lib/extensions/api-fetch";

export async function fetchInvoiceListRows<T>(): Promise<T[]> {
  const res = await apiFetch("/invoices/list-rows");
  const body = (await res.json().catch(() => null)) as {
    data?: T[];
    error?: unknown;
  } | null;
  if (!res.ok || !body || !Array.isArray(body.data)) {
    const error = body?.error;
    throw new Error(
      typeof error === "string" ? error : `list-rows answered ${res.status}`,
    );
  }
  return body.data;
}
