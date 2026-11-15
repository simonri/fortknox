import posthog from "posthog-js";
import { isAnalyticsEnabled, warnIfAnalyticsMisconfigured } from "./enabled";
import { purgeLegacyAnalyticsStorage } from "./purge-legacy-storage";
import { replayMaskText } from "./replay-masking";

/**
 * Client-side PostHog initialisation (port of Accounted's src/instrumentation-client.ts).
 *
 * Accounted ran this module before hydration (Next's instrumentation-client hook). The web shell calls
 * `initAnalytics()` once at boot, before the router renders; it is the ONLY place posthog.init() is called.
 *
 * Three choices here are deliberate and worth not "fixing":
 *
 * 1. `api_host: '/rl'` routes every request through a same-origin rewrite, so PostHog stays first-party: the strict
 *    CSP needs no third-party hosts and ad blockers have nothing to match on. (The rewrite itself is the web
 *    shell's serve config.)
 *
 * 2. `persistence: 'memory'` stores nothing on the device. That is what lets us run analytics without a
 *    cookie-consent banner. The cost is that an anonymous visitor's identity does not survive a hard reload;
 *    everything post-login is unaffected because the identify component re-identifies on every dashboard load.
 *    Surveys still write their own `seenSurvey_*` flags to localStorage: functional UI state, not tracking.
 *
 * 3. Deny-by-default replay masking. Replays show WHERE a user gets stuck (layout, clicks, static chrome), never
 *    what the user typed or what their books say. `maskAllInputs: true` with no `maskInputFn` masks every input
 *    value; `replay-masking.ts` masks every text node unless it sits under chrome (`data-ph-unmask`, or a `<th>`),
 *    and chrome is still pattern-scrubbed for amounts and person-/organisationsnummer. `data-ph-mask` beats
 *    `data-ph-unmask`: the nearest tagged ancestor wins, and mask wins when both land on the same element.
 */

/**
 * Hostnames that get the X-POSTHOG-DISTINCT-ID / X-POSTHOG-SESSION-ID headers, which is what lets a server error
 * captured by the API (api/common/analytics/request_errors.py) link back to this user's session replay.
 *
 * Deliberately our own origins only: listing a third-party host here would leak PostHog identifiers to it. PostHog
 * matches on hostname alone, so no protocol and no port.
 */
export function tracingHosts(): string[] {
  const hosts = ["localhost", "127.0.0.1"];
  for (const url of [
    import.meta.env.FORTKNOX_FRONTEND_URL,
    import.meta.env.FORTKNOX_API_BASE_URL,
  ]) {
    if (!url) continue;
    try {
      const { hostname } = new URL(url);
      if (!hosts.includes(hostname)) hosts.push(hostname);
    } catch {
      // Malformed or relative URL: skip rather than break init.
    }
  }
  return hosts;
}

export function initAnalytics(): void {
  // Clear anything Recapt left on the device. Runs unconditionally, BEFORE the analytics gate: a browser carrying
  // `__recapt_record_engine` must get cleaned up even on a build where PostHog itself is switched off.
  purgeLegacyAnalyticsStorage();

  if (!(warnIfAnalyticsMisconfigured() && isAnalyticsEnabled())) return;
  posthog.init(import.meta.env.FORTKNOX_POSTHOG_PROJECT_TOKEN!, {
    api_host: "/rl",
    ui_host: "https://eu.posthog.com",
    defaults: "2026-05-30",
    // Only create person profiles for users we actually identify: logged-out visitors stay anonymous and cheap.
    person_profiles: "identified_only",
    persistence: "memory",
    capture_exceptions: true,
    tracing_headers: tracingHosts(),
    session_recording: {
      maskAllInputs: true,
      maskTextSelector: "*",
      maskTextFn: replayMaskText,
    },
    debug: import.meta.env.DEV,
  });
}
