/**
 * Stub of Accounted's src/lib/auth/webauthn-mfa.ts:isWebauthnMfaEnabled (auth.api.05), added by tenancy.delta.04 for
 * SecurityKeySettings. Accounted's NEXT_PUBLIC_WEBAUTHN_MFA_ENABLED is off by default and Fortknox has no build
 * variable for it yet, so the flag reads off and the security-key row renders nothing. Auth's port wires the flag.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function isWebauthnMfaEnabled(): boolean {
  return false;
}
