import posthog from "posthog-js";
import { markPortStub } from "@/lib/port-stub";
import { isAnalyticsEnabled } from "./enabled";
import {
  type AnalyticsCompanyInput,
  type AnalyticsUserInput,
  buildGroupProperties,
  buildPersonProperties,
} from "./properties";

export interface SignedInAnalyticsInput {
  /**
   * False only when the person switched analytics off. The layouts pass
   * `user_preferences.analytics_consent !== false`, so a person never asked
   * (null) is on, with the opt-out in Inställningar, Konto.
   */
  analyticsOn: boolean;
  user: AnalyticsUserInput;
  /** Server-computed HMAC of userId (lib/analytics/identity-hash.ts); null off hosted. */
  identityHash?: string | null;
  /** The active company. Absent before the person has one (the onboarding layout). */
  company?: AnalyticsCompanyInput;
}

/**
 * Stub of Accounted's src/lib/analytics/identify.ts identifySignedInPerson (platform.api.09), called by
 * AnalyticsIdentify (web_shell.delta.01). Until the owner ports it with lib/analytics/client.ts (initAnalytics,
 * analyticsReady), it keeps what AnalyticsIdentify did at the previous pin, behind the new opt-out: nothing when
 * analytics is switched off, else setIdentity, identify and (with a company) group on the PostHog instance the
 * instrumentation client started.
 */
export function identifySignedInPerson(input: SignedInAnalyticsInput): boolean {
  markPortStub("src/lib/analytics/identify.ts:identifySignedInPerson");
  if (!input.analyticsOn) return false;
  if (!isAnalyticsEnabled()) return false;

  const { user, identityHash, company } = input;
  try {
    if (identityHash) posthog.setIdentity(user.userId, identityHash);
    posthog.identify(user.userId, buildPersonProperties(user));
    if (company?.id && company.name) {
      posthog.group("company", company.id, buildGroupProperties(company));
    }
  } catch {
    // Telemetry must never break the page that identified the person.
  }
  return true;
}
