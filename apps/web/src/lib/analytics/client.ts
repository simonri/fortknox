import posthog from "posthog-js";
import { isAnalyticsEnabled } from "@/lib/analytics/enabled";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of captureAnalyticsEvent from Accounted's src/lib/analytics/client.ts (platform.api.09). Head waits for the
 * lazily loaded SDK behind a consent-gated start; Fortknox still starts PostHog at boot
 * (lib/analytics/instrumentation-client.ts), so this keeps the capture its callers made before head moved them here:
 * the enabled gate and a capture that never throws. platform replaces this file with the port of client.ts.
 */
export function captureAnalyticsEvent(
  event: string,
  properties?: Record<string, unknown>,
): void {
  markPortStub("src/lib/analytics/client.ts:captureAnalyticsEvent");
  if (!isAnalyticsEnabled()) return;
  try {
    posthog.capture(event, properties);
  } catch {
    // Telemetry must never affect the flow that reported it.
  }
}

/**
 * Non-throwing stub of src/lib/analytics/client.ts's stopAnalytics (platform; its port is on port/platform, not yet
 * on master). The account page's analytics row (AnalyticsConsentRow, tenancy.web.08) calls it when consent is
 * withdrawn, right before reloading the page; the reload drops the boot-started SDK, so it does nothing.
 * Platform's client.ts replaces this file. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */
export function stopAnalytics(): void {
  markPortStub("src/lib/analytics/client.ts:stopAnalytics");
}

/**
 * Stub of Accounted's src/lib/analytics/client.ts captureBoundaryError (platform.api.09), called by the dashboard and
 * global error boundaries (web_shell.delta.01). The real one sends the exception to PostHog Error Tracking; it never
 * throws and never affects the boundary that reported it, so the stub is a no-op until the owner ports it.
 */
export function captureBoundaryError(
  _error: unknown,
  _boundary: string,
  _autoReload = false,
): void {
  markPortStub("src/lib/analytics/client.ts:captureBoundaryError");
}
