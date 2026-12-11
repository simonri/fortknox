/**
 * Security keys (WebAuthn: YubiKey, platform authenticators) as a second factor next to TOTP (crm#1448). Port of
 * Accounted's src/lib/auth/webauthn-mfa.ts (auth.api.05): the flag SecurityKeySettings reads and the base64url codec
 * webauthn-browser.ts uses.
 *
 * Off by default. The flag gates ENROLMENT only: a factor that already exists can always be used to reach AAL2, so
 * switching the flag off never locks anyone out. Fortknox: security keys are Auth0 MFA factors (the enrol, challenge
 * and verify routes are replaced by Universal Login), and the flag is the FORTKNOX_WEBAUTHN_MFA_ENABLED build
 * variable (Accounted's NEXT_PUBLIC_WEBAUTHN_MFA_ENABLED; flagEnabled's "on only for exactly 'true'"). Turning it on
 * needs WebAuthn enabled as an MFA factor in the Auth0 tenant as well.
 */

import { isSelfHosted } from "@/lib/analytics/enabled";

export function isWebauthnMfaEnabled(): boolean {
  if (isSelfHosted()) return false;
  return import.meta.env.FORTKNOX_WEBAUTHN_MFA_ENABLED === "true";
}

/** WebAuthn binary fields travel as base64url (no padding) in JSON. */
export function bytesToBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

export function base64UrlToBytes(value: string): Uint8Array<ArrayBuffer> {
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

/**
 * Turn credential options back into their JSON form: every binary field (ArrayBuffer or a typed-array view) is
 * re-encoded as base64url, plain values pass through.
 */
export function toWebauthnJson(value: unknown): unknown {
  if (value instanceof ArrayBuffer)
    return bytesToBase64Url(new Uint8Array(value));
  if (ArrayBuffer.isView(value)) {
    return bytesToBase64Url(
      new Uint8Array(value.buffer, value.byteOffset, value.byteLength),
    );
  }
  if (Array.isArray(value)) return value.map(toWebauthnJson);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([key, inner]) => [
        key,
        toWebauthnJson(inner),
      ]),
    );
  }
  return value;
}
