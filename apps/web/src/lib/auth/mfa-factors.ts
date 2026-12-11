import {
  fetchMfaStatus,
  fetchSessionUser,
  isInsufficientAal,
  unenrollFactor,
} from "@/lib/auth/session-client";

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
 * The two reads SecuritySettings (tenancy.web.05) made with the browser Supabase client on mount:
 * `auth.mfa.listFactors()` and `auth.getUser()`. Accounted's head reads them through session-client
 * (`fetchMfaStatus()` and `fetchSessionUser()`, GET /auth/mfa and GET /auth/me), and so does this: the TOTP factors
 * of the status, and the user's app_metadata. A failed read resolves null, as each read's error result did.
 */
export async function fetchOwnSecurityStatus(): Promise<OwnSecurityStatus> {
  const [status, user] = await Promise.all([
    fetchMfaStatus(),
    fetchSessionUser(),
  ]);
  return {
    factors: status
      ? {
          totp: status.factors
            .filter((factor) => factor.factor_type === "totp")
            .map((factor) => ({
              id: factor.id,
              status: factor.status === "verified" ? "verified" : "unverified",
            })),
        }
      : null,
    user: user ? { app_metadata: user.app_metadata } : null,
  };
}

/** GoTrue's refusal text for an unenrolment below AAL2, which SecuritySettings matches to send the user to step up. */
export const AAL2_REQUIRED_TO_UNENROLL =
  "AAL2 required to unenroll verified factor";

/**
 * `auth.mfa.unenroll({ factorId })`, which SecuritySettings called to turn MFA off: POST /auth/mfa/unenroll through
 * session-client's `unenrollFactor`. The component tells a refusal below AAL2 by "AAL2" in the message, as GoTrue
 * worded it; the API's envelope carries the localised message, so that refusal (`isInsufficientAal`) answers with
 * GoTrue's text, and every other error with the server's message.
 */
export async function unenrollOwnMfaFactor(
  factorId: string,
): Promise<{ error: { message?: string } | null }> {
  const { error } = await unenrollFactor(factorId);
  if (!error) return { error: null };
  return {
    error: {
      message: isInsufficientAal(error)
        ? AAL2_REQUIRED_TO_UNENROLL
        : error.message,
    },
  };
}
