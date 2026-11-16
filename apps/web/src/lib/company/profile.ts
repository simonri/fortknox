import { apiFetch } from "@/lib/extensions/api-fetch";

/** The cached Bolagsuppgifter columns of the active company's companies row. */
export interface CompanyProfileRow {
  tic_snapshot: unknown;
  tic_snapshot_fetched_at: string | null;
  org_number: string | null;
}

/**
 * GET /company/profile (tenancy.web.01): the read the settings Företag panel and the payment-account panel made with
 * the browser Supabase client (`companies.select('tic_snapshot, tic_snapshot_fetched_at, org_number')
 * .eq('id', company.id).maybeSingle()`). Like that read it never rejects: a failed request settles as null, the
 * `{ data: null }` a failed PostgREST read handed the callers.
 */
export async function fetchCompanyProfile(): Promise<CompanyProfileRow | null> {
  try {
    const res = await apiFetch("/company/profile", { cache: "no-store" });
    if (!res.ok) return null;
    const json = (await res.json()) as { data?: CompanyProfileRow | null };
    return json.data ?? null;
  } catch {
    return null;
  }
}
