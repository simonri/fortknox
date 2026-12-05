import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The browser side of Accounted's refreshCompanyProfileAction (src/lib/company/tic-refresh.ts, a server action; the
 * API's port is api.companies.tic_refresh behind POST /company/profile/refresh). The route acts on the active company,
 * which is the company the settings Företag panel passes; `companyId` is kept for the action's signature.
 */

export interface RefreshCompanyProfileResult {
  ok?: true;
  snapshot?: Record<string, unknown> | null;
  fetchedAt?: string;
  // Error *codes*, translated by the caller (same pattern as company/actions.ts):
  //   unauthorized | org_number_invalid | persist_failed | not_found
  error?: string;
  /** The day the lookup budget resumes (Accounted's tic-refresh.ts at the pin): on `paused`, and on a fetch that
   *  left sections incomplete. Absent until the API's tic_refresh answers it. */
  resumesOn?: string;
}

export async function refreshCompanyProfileAction(
  _companyId: string,
  orgNumberRaw: string,
): Promise<RefreshCompanyProfileResult> {
  const res = await apiFetch("/company/profile/refresh", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ orgNumber: orgNumberRaw }),
  });
  // A server action that failed in transit rejected; the panel then showed nothing. 401 is the action's unauthorized.
  if (res.status === 401) return { error: "unauthorized" };
  if (!res.ok) return { error: "persist_failed" };
  return (await res.json()) as RefreshCompanyProfileResult;
}
