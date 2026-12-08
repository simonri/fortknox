import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/onboarding/step-event.ts (onboarding.api.03), read by useOnboardingStepEvent
 * (web_shell.web.06). The hook must never throw (telemetry never affects the journey), so nextStepEvent answers
 * null (no event) until onboarding ports the funnel. The constant and the types are the TS's own.
 */
export const ONBOARDING_STEP_EVENT = "onboarding_step_viewed";

export type OnboardingJourneyName = "company" | "books";

export interface OnboardingStepInput {
  journey: OnboardingJourneyName;
  /** The step id, as the journey's navigation records it. */
  step: string;
  /** False until the tab's draft is restored (useOnboardingNavigation): no step is shown before that. */
  ready: boolean;
  /** Company journey: the first company or another one. */
  mode?: string | null;
  /** Company journey: the company form, once known. */
  entityType?: string | null;
  /** Books act: migration or a fresh start, once chosen. */
  path?: string | null;
  /** Books act: the provider picked, once picked. */
  provider?: string | null;
}

export interface OnboardingStepEvent {
  /** The step entry this event stands for; the next event needs a different one. */
  key: string;
  properties: Record<string, string>;
}

export function nextStepEvent(
  _lastKey: string | null,
  _input: OnboardingStepInput,
): OnboardingStepEvent | null {
  markPortStub("src/lib/onboarding/step-event.ts:nextStepEvent");
  return null;
}
