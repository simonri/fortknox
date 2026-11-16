/**
 * The browser half of Accounted's src/lib/auth/mfa.ts: the step-up predicate the auth surfaces mirror (the API
 * enforces the same rule in services/api/src/api/auth/mfa.py). On hosted, anyone with a verified factor is stepped
 * up to AAL2; self-hosted deployments have no MFA gates.
 */

import { isSelfHosted } from "@/lib/analytics/enabled";

/**
 * Hosted config that every user must enrol a factor (Accounted's NEXT_PUBLIC_REQUIRE_MFA, here the
 * FORTKNOX_REQUIRE_MFA build variable; flagEnabled's "on only for exactly 'true'"). Added by tenancy.web.05 for
 * SecuritySettings, which hides the disable-MFA action when it is on.
 */
export function isMfaRequired(): boolean {
  if (isSelfHosted()) return false;
  return import.meta.env.FORTKNOX_REQUIRE_MFA === "true";
}

interface MfaUser {
  app_metadata?: Record<string, unknown>;
}

/** A time-boxed exemption: `app_metadata.mfa_exempt_until` in the future. Anything malformed enforces MFA. */
export function isMfaExemptionActive(
  user: MfaUser,
  now: Date = new Date(),
): boolean {
  const until = user.app_metadata?.mfa_exempt_until;
  if (typeof until !== "string") return false;
  const expires = Date.parse(until);
  if (Number.isNaN(expires)) return false;
  return expires > now.getTime();
}

/** BankID-linked users (BankID is inherently 2FA) and a live exemption stand outside every MFA gate. */
export function isMfaExempt(user: MfaUser): boolean {
  if (user.app_metadata?.bankid_linked) return true;
  return isMfaExemptionActive(user);
}

/** Whether a session below AAL2 must be stepped up, given that the user has a verified factor. */
export function mfaStepUpApplies(user: MfaUser): boolean {
  if (isSelfHosted()) return false;
  return !isMfaExempt(user);
}
