import { markPortStub, PortStub } from "@/lib/port-stub";

/** A TOTP factor as SecuritySettings reads it (GoTrue's Factor, the two fields used). */
export interface OwnMfaFactor {
  id: string;
  status: "verified" | "unverified";
}

/** What SecuritySettings' status effect read from the browser Supabase client. */
export interface OwnSecurityStatus {
  /** `auth.mfa.listFactors()`'s data: null on an error result. */
  factors: { totp: OwnMfaFactor[] } | null;
  /** `auth.getUser()`'s user: null on an error result. */
  user: { app_metadata?: Record<string, unknown> } | null;
}

/**
 * Stub of the two reads SecuritySettings (tenancy.web.05) made with the browser Supabase client on mount:
 * `auth.mfa.listFactors()` and `auth.getUser()`. Under Auth0 the caller's factors and app_metadata are a server
 * lookup (api.auth.identity), so auth replaces this with a read over its API. Until then it resolves what both reads
 * handed back on an error result (`{ data: null }` / `{ data: { user: null } }`): no verified factor and an unknown
 * password state, so the MFA row settles on "inactive" instead of a spinner that never stops (the effect has no
 * catch). Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function fetchOwnSecurityStatus(): Promise<OwnSecurityStatus> {
  markPortStub(
    "src/components/settings/SecuritySettings.tsx:auth.mfa.listFactors/auth.getUser",
  );
  return { factors: null, user: null };
}

/**
 * Stub of `auth.mfa.unenroll({ factorId })`, which SecuritySettings called to turn MFA off. The real port resolves
 * `{ error }` (GoTrue's error, whose message names AAL2 when the session must step up first). Until auth ports it,
 * it rejects into the component's generic error toast; with the status stub above no factor is ever shown, so the
 * button that calls it does not render. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function unenrollOwnMfaFactor(
  _factorId: string,
): Promise<{ error: OwnMfaError | null }> {
  throw new PortStub(
    "src/components/settings/SecuritySettings.tsx:auth.mfa.unenroll",
  );
}

/** The error shape `isInsufficientAal` reads (session-client's AuthClientError, the fields used). */
export interface OwnMfaError {
  code?: string;
  message?: string;
  message_en?: string;
}

/**
 * GoTrue refused because the session is below AAL2 (step up via /mfa/verify). Copied from Accounted's
 * src/lib/auth/session-client.ts (auth.api.05's row) by tenancy.delta.04, for SecuritySettings at the pin; auth's
 * port of session-client replaces this file.
 */
export function isInsufficientAal(error: OwnMfaError | null): boolean {
  if (!error) return false;
  return (
    error.code === "insufficient_aal" ||
    /aal2/i.test(error.message ?? "") ||
    /aal2/i.test(error.message_en ?? "")
  );
}
