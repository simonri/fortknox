/**
 * The invite toast across the callback's hard navigation. Accounted's login and MFA verify pages toasted an invite
 * problem themselves and then navigated client-side; here the outcome is known on the /auth/callback page, which
 * hard-navigates, so the problem is kept for one page load in sessionStorage and toasted by InviteProblemFlash
 * (components/auth, mounted by the auth provider) with the same keys (INVITE_PROBLEM_MESSAGE_KEYS).
 */

import {
  INVITE_PROBLEM_MESSAGE_KEYS,
  type InviteAcceptProblem,
} from "@/lib/auth/consume-invite-cookie";

export const INVITE_PROBLEM_FLASH_KEY = "fortknox-invite-problem";

/** Keep the problem for the next page load. Storage that refuses (private mode, blocked) loses the toast only. */
export function stashInviteProblem(problem: InviteAcceptProblem): void {
  try {
    window.sessionStorage.setItem(INVITE_PROBLEM_FLASH_KEY, problem);
  } catch {
    // The toast is informational; the invite cookie's own retry is unaffected.
  }
}

/** Read and remove the stashed problem: once only, and only a known one. */
export function takeInviteProblem(): InviteAcceptProblem | null {
  let value: string | null = null;
  try {
    value = window.sessionStorage.getItem(INVITE_PROBLEM_FLASH_KEY);
    if (value !== null)
      window.sessionStorage.removeItem(INVITE_PROBLEM_FLASH_KEY);
  } catch {
    return null;
  }
  if (value && Object.hasOwn(INVITE_PROBLEM_MESSAGE_KEYS, value))
    return value as InviteAcceptProblem;
  return null;
}
