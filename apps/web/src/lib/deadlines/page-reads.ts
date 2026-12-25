/**
 * The Viktiga datum page's two browser reads, which ran through supabase-js in Accounted: the deadlines not dismissed
 * (`*, customer:customers(name), source_document:document_attachments(file_name)`, by due date) and the overdue
 * customer invoices (filterOverdueInvoices). GET /deadlines/page answers every row of both for the active company.
 *
 * Rejects when either read failed, as fetchAllRows threw.
 */
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { OverdueSummaryRow } from "@/lib/worklist/overdue-summary";
import type { Deadline } from "@/types";

export interface DeadlinePageRows {
  deadlines: Deadline[];
  overdue_invoices: OverdueSummaryRow[];
}

export async function fetchDeadlinePage(): Promise<DeadlinePageRows> {
  const res = await apiFetch("/deadlines/page");
  const body = (await res.json().catch(() => null)) as {
    data?: DeadlinePageRows;
  } | null;
  if (!res.ok || !body?.data) {
    throw new Error(`deadlines/page answered ${res.status}`);
  }
  return body.data;
}
