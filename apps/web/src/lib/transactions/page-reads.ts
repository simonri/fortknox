/**
 * The transactions page's browser reads that ran through supabase-js (banking.web.02). Each answers the
 * `{ data | count, error }` pair the PostgREST query resolved to, so the ported components keep their branches;
 * the API scopes them to the active company, the company the components passed as `company_id`.
 *
 * - countBankSyncRowsSince: BankSyncSinceLastVisit's head count, GET /transactions/bank-sync-count.
 * - fetchBankConnectionStatus: BankSyncStatusChip's bank_connections select, GET /bank-connections/status.
 *
 * A network failure or a non-2xx answer resolves with `error` set, as supabase-js resolved (never rejected).
 */
import { apiFetch } from "@/lib/extensions/api-fetch";

export interface PageReadError {
  message: string;
}

async function readJson<T>(
  path: string,
): Promise<{ body: T | null; error: PageReadError | null }> {
  try {
    const res = await apiFetch(path);
    const body = (await res.json().catch(() => null)) as
      | (T & { error?: string })
      | null;
    if (!res.ok || !body) {
      return {
        body: null,
        error: { message: body?.error ?? `HTTP ${res.status}` },
      };
    }
    return { body, error: null };
  } catch (e) {
    return {
      body: null,
      error: { message: e instanceof Error ? e.message : String(e) },
    };
  }
}

export async function countBankSyncRowsSince(
  since: string,
): Promise<{ count: number | null; error: PageReadError | null }> {
  const { body, error } = await readJson<{ count: number }>(
    `/transactions/bank-sync-count?since=${encodeURIComponent(since)}`,
  );
  return { count: body?.count ?? null, error };
}

export interface BankConnectionStatusRow {
  id: string;
  status: string;
  last_synced_at: string | null;
  consent_expires: string | null;
}

export async function fetchBankConnectionStatus(): Promise<{
  data: BankConnectionStatusRow[] | null;
  error: PageReadError | null;
}> {
  const { body, error } = await readJson<{ data: BankConnectionStatusRow[] }>(
    "/bank-connections/status",
  );
  return { data: body?.data ?? null, error };
}
