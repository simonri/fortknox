import {
  consumeInviteCookie,
  type InviteAcceptPost,
  type InviteAcceptProblem,
  readInviteCookie,
} from "@/lib/auth/consume-invite-cookie";
import { mfaStepUpApplies } from "@/lib/auth/mfa";

/**
 * Invite handoff for the password-recovery flow (port of Accounted's src/app/(auth)/reset-password/invite-handoff.ts;
 * the /reset-password page that calls it lands with auth.web.01).
 *
 * `/reset-password` was the only session-establishing path that never picked the pre-auth invite cookie back up.
 * The server-side safety nets (`/onboarding`, `/select-company`) do not cover a consultant who already has a company
 * of their own, so without this they had no route back to the invitation after resetting their password.
 *
 * This module holds the decision only. The POST, the status classification and the "clear the cookie on a definitive
 * outcome, keep it otherwise" rule stay in `consume-invite-cookie.ts`.
 */

/** Only the field the MFA predicate reads off the authenticated user. */
export interface InviteHandoffUser {
  app_metadata?: Record<string, unknown>;
}

/** Current vs required assurance level for the live session. */
export interface InviteHandoffAssuranceLevel {
  currentLevel: string | null;
  nextLevel: string | null;
}

export interface InviteHandoffDeps {
  /** The authenticated user, or null when it could not be read. */
  getUser: () => Promise<InviteHandoffUser | null>;
  /** The session's assurance levels, or null when they could not be read. */
  getAssuranceLevel: () => Promise<InviteHandoffAssuranceLevel | null>;
  /** Show the user a non-definitive outcome. */
  reportProblem: (problem: InviteAcceptProblem) => void;
  /** The acceptance transport (default: the API client). */
  post?: InviteAcceptPost;
}

/**
 * Where a user whose invite survived an inconclusive attempt is sent so the server can retry it: `/select-company`
 * re-runs the acceptance on every load and, unlike `/onboarding`, is reachable for a user who already has a company.
 */
export const INVITE_RETRY_DESTINATION = "/select-company";

/** Where a settled invite lands the user. */
export const INVITE_ACCEPTED_DESTINATION = "/";

/**
 * Accept a pending invitation once the password reset itself is finished.
 *
 * MUST be called only after `POST /account/password` has returned 2xx, so no membership is ever created off a
 * half-completed recovery. Authorization is not this function's business: the team-accept route re-authorizes every
 * attempt.
 *
 * Returns the path to hard-navigate to, or null to keep the caller's normal post-reset navigation. Never throws, so a
 * hiccup in the invite handoff can never be mistaken for a failed password reset.
 */
export async function handoffPendingInvite(
  deps: InviteHandoffDeps,
): Promise<string | null> {
  // No invitation in flight: no requests, no toast, untouched flow.
  if (!readInviteCookie()) return null;

  if (await mfaStepUpOwed(deps)) return null;

  const invite = await consumeInviteCookie({ post: deps.post });
  if (invite.problem) deps.reportProblem(invite.problem);

  if (invite.accepted) return INVITE_ACCEPTED_DESTINATION;

  // Retain-and-retry, for transient failures only. `wrong_email` is deterministic for this account and `spent`
  // already destroyed the token, so neither gains anything from the server-side retry.
  if (invite.disposition === "retryable") return INVITE_RETRY_DESTINATION;

  return null;
}

/**
 * True when the API would reject the acceptance for want of a step-up. A recovery session is AAL1, and a pending
 * step-up answers a bare 403 that the classifier cannot tell apart from an email mismatch, so the attempt is deferred
 * on exactly the step-up condition (`mfaStepUpApplies` plus aal1-with-aal2-required): the cookie survives and
 * `/mfa/verify` consumes it once the second factor is in. A failed read falls through to the attempt.
 */
async function mfaStepUpOwed(deps: InviteHandoffDeps): Promise<boolean> {
  try {
    const user = await deps.getUser();
    if (!user || !mfaStepUpApplies(user)) return false;

    const aal = await deps.getAssuranceLevel();
    return aal?.nextLevel === "aal2" && aal.currentLevel === "aal1";
  } catch (err) {
    console.error("[reset-password] could not read the session MFA state", err);
    return false;
  }
}
