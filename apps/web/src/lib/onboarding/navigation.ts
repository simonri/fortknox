import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/onboarding/navigation.ts (onboarding.api.02), which useOnboardingNavigation
 * (web_shell.web.03) reads. Only the onboarding pages call the hook, and they land with the onboarding module, which
 * replaces this file with the port and closes its row in stubs/web_shell.csv.
 */

/** Tab-local drafts expire; answers stay out of URLs and browser history entries. */
export const DRAFT_TTL_MS = 2 * 60 * 60 * 1000;

export interface NavigationDraft<S> {
  version: 1;
  updatedAt: number;
  index: number;
  entries: Array<{ step: string; state: S }>;
}

export function readNavigationDraft<S>(
  _raw: string | null,
  _now: number,
): NavigationDraft<S> | null {
  throw new PortStub("src/lib/onboarding/navigation.ts:readNavigationDraft");
}

export function recordNavigation<S>(
  _draft: NavigationDraft<S> | null,
  _step: string,
  _state: S,
  _now: number,
  _beforeStep?: (previous: S, current: S) => S,
): NavigationDraft<S> {
  throw new PortStub("src/lib/onboarding/navigation.ts:recordNavigation");
}
