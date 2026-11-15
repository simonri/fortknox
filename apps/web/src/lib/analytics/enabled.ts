/**
 * PostHog analytics gate (port of Accounted's lib/analytics/enabled.ts; the API has the server twin in
 * api/common/analytics/enabled.py).
 *
 * Analytics is a HOSTED-ONLY feature. Self-hosted deployments never load PostHog: an AGPL operator running their
 * own instance should not have their users' behaviour shipped to our project. Self-hosted short-circuits first,
 * then the project token decides.
 */

export const POSTHOG_TOKEN_VAR = "FORTKNOX_POSTHOG_PROJECT_TOKEN";

/** Accounted's flagEnabled: on only for exactly "true". */
export function isSelfHosted(): boolean {
  return import.meta.env.FORTKNOX_SELF_HOSTED === "true";
}

export function isAnalyticsEnabled(): boolean {
  if (isSelfHosted()) return false;
  return Boolean(import.meta.env.FORTKNOX_POSTHOG_PROJECT_TOKEN);
}

/**
 * A missing token must never break the app, but it must not fail silently either: without it every capture is
 * dropped and the integration looks healthy while zero events arrive. So we warn loudly in development and stay a
 * no-op in production.
 *
 * Returns true when the caller should proceed with initialisation.
 */
export function warnIfAnalyticsMisconfigured(): boolean {
  if (isAnalyticsEnabled()) return true;

  // Self-hosted is a deliberate off, not a misconfiguration: stay quiet.
  if (isSelfHosted()) return false;

  if (import.meta.env.DEV) {
    // console, not the logger: this runs before anything else is wired, and the point is for a developer to see
    // it in the devtools console immediately.
    console.warn(
      `${POSTHOG_TOKEN_VAR} variable required by PostHog is missing or un-configured, ` +
        "this causes events to be silently missed. This error stops appearing once " +
        `${POSTHOG_TOKEN_VAR} is configured`,
    );
  }
  return false;
}
