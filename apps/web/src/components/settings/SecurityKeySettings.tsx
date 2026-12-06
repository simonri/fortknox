"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Security keys (WebAuthn) as a second factor next to TOTP (crm#1448). In
 * Accounted it renders nothing unless NEXT_PUBLIC_WEBAUTHN_MFA_ENABLED is on,
 * so the security settings stay exactly as they were until the flag flips.
 *
 * Stub of Accounted's src/components/settings/SecurityKeySettings.tsx (tenancy.web.08's row), added by
 * tenancy.delta.04 because SecuritySettings mounts it at the pin. The row reads auth's session-client (WebAuthn
 * enrol, verify and unenrol, the factor list) and webauthn-mfa's flag, none of which Fortknox has yet: under Auth0
 * the factors are an auth lookup (PLAN 4.4). It renders nothing, which is what Accounted rendered with the flag off.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function SecurityKeySettings() {
  markPortStub("src/components/settings/SecurityKeySettings.tsx");
  return null;
}
