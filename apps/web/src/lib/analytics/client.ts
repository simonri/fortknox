import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/lib/analytics/client.ts's stopAnalytics (platform; its port is on port/platform, not yet
 * on master). The account page's analytics row (AnalyticsConsentRow, tenancy.web.08) calls it when consent is
 * withdrawn, right before reloading the page. PostHog does not start in a Fortknox tab until platform's client
 * lands, so there is nothing to stop: it does nothing. Platform's client.ts replaces this file. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */
export function stopAnalytics(): void {
  markPortStub("src/lib/analytics/client.ts:stopAnalytics");
}
