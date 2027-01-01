/**
 * The explicit-choice marker of Accounted's src/lib/company/context.ts (COMPANY_PICKED_COOKIE): a session cookie that
 * says the person entered this company themselves. The active company can be the session's fallback, so without the
 * marker Hem sends a byrå owner to the cockpit instead of an auto-resolved client. Accounted's server set it
 * (setActiveCompany); in Fortknox the API lives on another origin, so the browser holds it (DECISIONS tenancy.api.03)
 * and the sign-out clears it (lib/auth/session-client.ts SESSION_BOUND_COOKIES).
 */
export const COMPANY_PICKED_COOKIE = "gnubok-company-picked";

export function markCompanyPicked(): void {
  if (typeof document === "undefined") return;
  const secure = window.location.protocol === "https:" ? "; secure" : "";
  try {
    // biome-ignore lint/suspicious/noDocumentCookie: the SPA holds this cookie; Accounted's server set it
    document.cookie = `${COMPANY_PICKED_COOKIE}=1; path=/; samesite=lax${secure}`;
  } catch {
    // Cookie access can be blocked: the person lands as if they had not chosen.
  }
}

export function isCompanyPicked(
  cookieHeader: string = typeof document !== "undefined" ? document.cookie : "",
): boolean {
  return cookieHeader
    .split(";")
    .some((part) => part.trim().startsWith(`${COMPANY_PICKED_COOKIE}=`));
}
