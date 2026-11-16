/**
 * What Accounted's login and register pages read from GoTrue's /auth/v1/settings (src/lib/auth/gotrue-providers.ts,
 * closed as replaced: DECISIONS 2026-11-15 auth.api.01). Under Auth0 the external providers and SAML are Universal
 * Login's connections, so the panel lists none of its own; email+password login and self-service signup are on, as on
 * Accounted's hosted deployment (POST /auth/signup refuses when the tenant disables signups).
 */
export const AUTH_SETTINGS = {
  passwordLoginEnabled: true,
  registrationEnabled: true,
} as const;

/** The acr_values an Auth0 MFA step-up asks for (the post-login Action challenges the enrolled factor on it). */
export const MFA_STEP_UP_ACR =
  "http://schemas.openid.net/pape/policies/2007/06/multi-factor";

/** The authorization parameter the post-login Action reads to enrol a TOTP factor (api.authentication.enrollWith). */
export const MFA_ENROLL_PARAM = "fortknox_mfa";

/** The callback path a page's Auth0 sign-in returns through, carrying the destination the page honoured itself. */
export function callbackReturnPath(
  returnTo: string,
  extra: Record<string, string> = {},
): string {
  return `/auth/callback?${new URLSearchParams({ next: returnTo, returnTo, ...extra })}`;
}

/** The callback key /mfa/verify adds: its return settles a pending invite, as Accounted's handleVerify did. */
export const MFA_VERIFY_RETURN = { step: "mfa_verify" } as const;

/** The platform's terms on the marketing site (Accounted's https://accounted.se/terms, on Fortknox's placeholder domain). */
export const TERMS_URL = "https://fortknox.example/terms";
