import { SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON } from "@/lib/auth/session-timeout-shared";
import { markPortStub } from "@/lib/port-stub";

/**
 * Browser half of Accounted's server-held session (src/lib/auth/session-client.ts, auth.api.05). Only what the
 * auth.delta.01 pages call is here; the rest of the file is auth.api.05's.
 */

/** The auth context's logout (providers/auth): ends this browser's Auth0 session and lands on `returnTo`. */
export type LeaveSession = (options: { returnTo: string }) => void;

/**
 * "Logga ut från alla enheter", then /login. Accounted asked POST /api/auth/logout with scope global and landed on
 * /login, or on /login?reason=everywhere_unconfirmed when the auth server did not confirm the revocation. That route
 * is auth.api.04's and not ported yet, so nothing here can confirm the other devices: this browser signs out and the
 * login page says, truthfully, that the other devices are not confirmed signed out.
 */
export async function signOutEverywhereAndLeave(
  leave: LeaveSession,
): Promise<void> {
  markPortStub("src/lib/auth/session-client.ts:signOutEverywhereAndLeave");
  leave({
    returnTo: `/login?reason=${SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON}`,
  });
}
