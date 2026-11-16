/**
 * Client-side Cloudflare Turnstile rollout state (port of Accounted's src/lib/auth/turnstile.ts).
 *
 * The public site key (FORTKNOX_TURNSTILE_SITE_KEY, RULINGS 2026-11-15 ruling 7) is intentionally safe to ship to
 * the browser. The matching secret stays on the API (FORTKNOX_TURNSTILE_SECRET_KEY, verified server-side by
 * POST /auth/signup and /auth/password-reset) and must never be added to this app. A generic Docker image contains a
 * sentinel until its entrypoint substitutes the operator's runtime value, so an unsubstituted sentinel must fail
 * open as "disabled" rather than render a broken widget.
 */

const UNCONFIGURED_SITE_KEYS = new Set([
  "",
  "__NEXT_PUBLIC_TURNSTILE_SITE_KEY__",
  "__FORTKNOX_TURNSTILE_SITE_KEY__",
]);

export type TurnstileRolloutState = "disabled" | "client-enabled";

function configuredSiteKey(): string | undefined {
  return import.meta.env.FORTKNOX_TURNSTILE_SITE_KEY;
}

export function resolveTurnstileSiteKey(
  value: string | undefined = configuredSiteKey(),
): string | null {
  const siteKey = value?.trim() ?? "";
  return UNCONFIGURED_SITE_KEYS.has(siteKey) ? null : siteKey;
}

export function getTurnstileRolloutState(
  value: string | undefined = configuredSiteKey(),
): TurnstileRolloutState {
  return resolveTurnstileSiteKey(value) ? "client-enabled" : "disabled";
}

export function captchaTokenOptions(token: string | null | undefined): {
  captchaToken?: string;
} {
  const captchaToken = token?.trim();
  return captchaToken ? { captchaToken } : {};
}

/**
 * Missing CAPTCHA configuration is an intentional rollout state: existing Auth flows keep working until the public
 * site key is deployed. Once a site key exists, every protected form fails closed until Turnstile supplies a token.
 */
export function isTurnstileSubmissionBlocked(
  token: string | null | undefined,
  siteKeyValue: string | undefined = configuredSiteKey(),
): boolean {
  return (
    resolveTurnstileSiteKey(siteKeyValue) !== null &&
    !captchaTokenOptions(token).captchaToken
  );
}
