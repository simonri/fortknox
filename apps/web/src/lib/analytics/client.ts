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
