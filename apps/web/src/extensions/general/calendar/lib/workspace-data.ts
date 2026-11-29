import type {
  Deadline,
  DeadlineFormValues,
} from "@/components/deadlines/DeadlineForm";
import type { Invoice } from "@/extensions/general/calendar/components/PaymentCalendar";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { PortStub } from "@/lib/port-stub";
import { fetchCustomers } from "@/lib/reference-data/fetchers";

/**
 * The calendar workspace's reads and writes (CalendarWorkspace, integrations_core.web.03). Accounted ran them in the
 * browser through supabase-js under RLS; Fortknox has no browser database client, so each becomes an API call made by
 * the module that owns the table, and stays a stub until that module's route lands:
 *
 * - invoices (invoicing, ported): every invoice of the company with its customer's name, by due_date ascending, unpaged
 *   (`invoices.select('*, customer:customers(name)').order('due_date')`): GET /invoices/calendar-rows.
 * - deadlines (tax): not dismissed, with the customer's name, by due_date ascending (GET /deadlines with no filter);
 *   the insert (POST /deadlines) and the completion toggle (PUT /deadlines/{id}).
 * - customers (parties): id and name of the non-archived customers, by name: GET /customers (ported; its name order
 *   is the sv collation where Accounted's `.order('name')` used the database default).
 *
 * Each rejects on failure, as `if (error) throw error` did, so the workspace's toasts stay as written.
 */
const SOURCE = "src/components/extensions/general/CalendarWorkspace.tsx";

/** Every invoice of the active company with its customer's name, by due date: GET /invoices/calendar-rows (invoicing). */
export async function listCalendarInvoices(): Promise<Invoice[]> {
  const res = await apiFetch("/invoices/calendar-rows");
  const body = (await res.json().catch(() => null)) as {
    data?: Invoice[];
    error?: unknown;
  } | null;
  if (!res.ok || !body || !Array.isArray(body.data)) {
    const error = body?.error;
    throw new Error(
      typeof error === "string"
        ? error
        : `calendar-rows answered ${res.status}`,
    );
  }
  return body.data;
}

export async function listCalendarDeadlines(): Promise<Deadline[]> {
  throw new PortStub(
    `${SOURCE}:supabase.from('deadlines').select('*, customer:customers(name)')`,
  );
}

/** The non-archived customers of the active company, by name, as GET /customers lists them (parties). */
export async function listCalendarCustomers(): Promise<
  { id: string; name: string }[]
> {
  const customers = await fetchCustomers();
  return customers.map((c) => ({ id: c.id, name: c.name }));
}

export async function insertDeadline(_data: DeadlineFormValues): Promise<void> {
  throw new PortStub(`${SOURCE}:supabase.from('deadlines').insert`);
}

export async function updateDeadlineCompletion(
  _id: string,
  _patch: { is_completed: boolean; completed_at: string | null },
): Promise<void> {
  throw new PortStub(`${SOURCE}:supabase.from('deadlines').update`);
}
