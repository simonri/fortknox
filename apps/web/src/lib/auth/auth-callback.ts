/**
 * The browser half of Accounted's GET /auth/callback (src/app/(auth)/auth/callback/route.ts), which the web app's
 * /auth/callback page runs (DECISIONS 2026-11-16 auth.api.01: the API's POST /auth/callback keeps everything that
 * followed the sign-in and answers where to go and which cookies to write).
 *
 * Three things stay in the browser:
 * - An emailed link's token_hash is only held (lib/auth/confirm-link.ts) and the browser sent to /auth/confirm; the
 *   button there continues the callback with the held token (`confirmClick`), so a mail scanner's fetch never spends
 *   it. Accounted's GET held it in a cookie and its POST verified it.
 * - On that click, a token that is an Auth0 ticket (a password reset, an address verification) is sent on to the
 *   tenant's ticket page. Only `type=email_change` tokens are the API's own (FOLLOWUPS: auth switch-on).
 * - The answer's cookie writes are applied to document.cookie before the hard navigation, as the route's redirect
 *   response carried them.
 */

import { apiUrl } from "@/lib/api-base-url";
import { MFA_VERIFY_RETURN } from "@/lib/auth/auth-settings";
import {
  confirmPageQuery,
  holdConfirmLinkToken,
  takeConfirmLinkToken,
} from "@/lib/auth/confirm-link";
import {
  consumeInviteCookie,
  INVITE_COOKIE_NAME,
  type InviteAcceptPost,
  readInviteCookie,
} from "@/lib/auth/consume-invite-cookie";
import { stashInviteProblem } from "@/lib/auth/invite-problem-flash";
import { persistLoginMethodHint } from "@/lib/auth/login-method";
import { safeReturnTo } from "@/lib/auth/safe-return-to";
import { setSessionAuthMethodHint } from "@/lib/auth/session-timeout-shared";
import { refreshAccessToken } from "@/lib/auth-token";

/**
 * The Authorization header for a call the auth pages make right after the session settles. It comes from the auth
 * context's token getter, never from the shared interceptor (lib/browser/api-auth), which the provider registers in
 * an effect that may not have run yet. No getter (signed out) or no token sends the request without one.
 */
export async function bearerHeaders(
  getAccessToken: (() => Promise<string | undefined>) | null,
): Promise<Record<string, string>> {
  if (!getAccessToken) return {};
  let token: string | undefined;
  try {
    token = await getAccessToken();
  } catch {
    token = undefined;
  }
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export interface FinishCallbackDeps {
  /** The signed-in session's token getter; null when no session came out of the sign-in. */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
  writeCookie?: (assignment: string) => void;
  readInviteCookie?: () => string | null;
  /** Fetches a fresh access token (bypassing the SDK cache), for an answer that changed the account's claims. */
  refreshSession?: () => Promise<void>;
  /** Ends the Auth0 session and lands on `returnTo` (the auth context's logout). */
  endSession?: (returnTo: string) => void;
  /** Records an invite problem for the destination page's toast (lib/auth/invite-problem-flash). */
  stashInviteProblem?: typeof stashInviteProblem;
  host?: string;
  /** The confirm click from /auth/confirm: spends the token the callback held for it. */
  confirmClick?: boolean;
  /** Holds an emailed link's token for the click (lib/auth/confirm-link.ts holdConfirmLinkToken). */
  holdToken?: (token: string) => void;
  /** Takes (and clears) the held token on the click (lib/auth/confirm-link.ts takeConfirmLinkToken). */
  takeHeldToken?: () => string | null;
}

/**
 * Runs the callback for the page's query: a mail ticket goes to Auth0; otherwise the API's post-login step answers
 * where to go and which cookies to write.
 */
export async function finishCallback(
  params: URLSearchParams,
  deps: FinishCallbackDeps,
): Promise<void> {
  const doFetch = deps.fetch ?? fetch;
  const navigate =
    deps.navigate ?? ((url: string) => window.location.replace(url));
  const writeCookie =
    deps.writeCookie ??
    ((assignment: string) => {
      // biome-ignore lint/suspicious/noDocumentCookie: the API's cookie writes, as the route's response set them
      document.cookie = assignment;
    });

  // A failed post-login step lands on the login page's error notice. In Accounted that meant no session; here the
  // Auth0 session already exists, so it is ended on the way (the logout returns to the same URL), and none of the
  // skipped post-login rules (MFA step-up, invite, landing) can be bypassed by staying signed in.
  const leaveOnFailure = (url: string) => {
    if (deps.getAccessToken && deps.endSession) deps.endSession(url);
    else navigate(url);
  };

  const type = params.get("type");
  const tokenHash = params.get("token_hash");
  // An emailed link only holds its token: nothing on arrival spends it, so a mail scanner's fetch leaves the link
  // working for the user. The confirm page's query never carries it.
  if (!deps.confirmClick && tokenHash) {
    (deps.holdToken ?? holdConfirmLinkToken)(tokenHash);
    const query = confirmPageQuery(params).toString();
    navigate(query ? `/auth/confirm?${query}` : "/auth/confirm");
    return;
  }
  // The click: the held token, or none when it is gone (a dead link, answered without spending anything).
  const heldToken = deps.confirmClick
    ? (deps.takeHeldToken ?? takeConfirmLinkToken)()
    : null;
  if (heldToken) {
    const ticketUrl = auth0TicketUrl(type, heldToken);
    if (ticketUrl) {
      navigate(ticketUrl);
      return;
    }
  }

  const body: Record<string, string | boolean | null> = {};
  for (const key of CALLBACK_QUERY_KEYS) body[key] = params.get(key);
  body.token_hash = heldToken;
  if (deps.confirmClick) body.confirm_click = true;
  body.invite_token = (deps.readInviteCookie ?? readInviteCookie)();
  body.host = deps.host ?? window.location.host;

  let answer: CallbackAnswer;
  try {
    const res = await doFetch(apiUrl("/auth/callback"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(await bearerHeaders(deps.getAccessToken)),
      },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(`auth callback failed: ${res.status}`);
    answer = (await res.json()) as CallbackAnswer;
  } catch (error) {
    console.error("[auth/callback] post-login step failed", error);
    const flow = params.get("flow") === "oauth" ? "oauth" : "signup";
    leaveOnFailure(`/login?error=auth_error&flow=${flow}`);
    return;
  }

  // The API's own failure answer (it rejected the bearer, or no session came out of the sign-in).
  if (answer.redirect.startsWith("/login?error=auth_error")) {
    leaveOnFailure(answer.redirect);
    return;
  }

  for (const assignment of cookieAssignments(answer)) writeCookie(assignment);
  // The API set has_password after a password reset finished at Auth0 (api.auth.callback adopt_provider_password):
  // the cached token still carries the old claims, which /mfa/enroll and /account/set-password read.
  if (deps.getAccessToken && answer.refresh_session) {
    await (deps.refreshSession ?? refreshAccessToken)();
  }
  if (deps.getAccessToken && params.get("method") === "password") {
    setSessionAuthMethodHint("password");
    persistLoginMethodHint("email");
  }

  // Accounted's password login and MFA verify ran acceptPendingInvite() once the session was complete: an accepted
  // invite landed on '/', and any other outcome showed the invite toast. The API's step accepts a matching invite
  // silently; one it left in place (another account, spent, a transient failure) is settled here as those pages did.
  if (
    deps.getAccessToken &&
    returnsFromAuthPage(params) &&
    keepsInviteCookie(answer)
  ) {
    const token = (deps.readInviteCookie ?? readInviteCookie)();
    if (token) {
      const getAccessToken = deps.getAccessToken;
      const post: InviteAcceptPost = async (path, inviteBody) => {
        const res = await doFetch(apiUrl(path), {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...(await bearerHeaders(getAccessToken)),
          },
          body: JSON.stringify(inviteBody),
        });
        return { status: res.status };
      };
      const invite = await consumeInviteCookie({ token, post });
      if (invite.accepted) {
        navigate("/");
        return;
      }
      if (invite.problem) {
        (deps.stashInviteProblem ?? stashInviteProblem)(invite.problem);
      }
    }
  }

  navigate(callbackDestination(answer, params.get("returnTo")));
}

/**
 * A return from the login page's email method (`method=password`) or from /mfa/verify (`step=mfa_verify`), the two
 * pages that called acceptPendingInvite. /mfa/enroll's return also carries `returnTo` but never settled an invite.
 */
function returnsFromAuthPage(params: URLSearchParams): boolean {
  return (
    params.get("method") === "password" ||
    params.get("step") === MFA_VERIFY_RETURN.step
  );
}

/**
 * True when the answer is a completed sign-in that left the invite cookie in place. The MFA step-up is not one: the
 * invite is settled on the way back from /mfa/verify, as Accounted's login went to the step-up before the invite.
 */
function keepsInviteCookie(answer: CallbackAnswer): boolean {
  if (isFixedAnswer(answer.redirect)) return false;
  if (answer.delete_cookies.includes(INVITE_COOKIE_NAME)) return false;
  return !answer.set_cookies.some(
    (cookie) =>
      cookie.name === INVITE_COOKIE_NAME || cookie.name === "gnubok-company-id",
  );
}

/** The answers a page destination never overrides: the step-up, a failure, a recovery and the email-change page. */
function isFixedAnswer(redirect: string): boolean {
  return (
    redirect.startsWith("/mfa/verify") ||
    redirect.startsWith("/login") ||
    redirect.startsWith("/reset-password") ||
    redirect.startsWith("/auth/email-change")
  );
}

/** The query keys of Accounted's callback, forwarded to the API as they are. */
export const CALLBACK_QUERY_KEYS = [
  "code",
  "token_hash",
  "type",
  "next",
  "flow",
  "error",
  "error_code",
  "message",
] as const;

export type CallbackQueryKey = (typeof CALLBACK_QUERY_KEYS)[number];

export interface CallbackCookieWrite {
  name: string;
  value: string;
  path?: string;
  http_only?: boolean;
  secure?: boolean;
  same_site?: string;
  max_age?: number;
}

export interface CallbackAnswer {
  redirect: string;
  set_cookies: CallbackCookieWrite[];
  delete_cookies: string[];
  /** The account's app_metadata changed under this session: re-read the token before navigating. */
  refresh_session?: boolean;
}

const DEFAULT_RECOVERY_TICKET_PATH = "/u/reset-verify";
const DEFAULT_VERIFY_TICKET_PATH = "/u/email-verification";

/**
 * The Auth0 page a mail link's ticket opens, or null when the token is the API's own (email_change) or no tenant is
 * configured. The paths are the tenant's (Classic and New Universal Login differ), set at switch-on.
 */
export function auth0TicketUrl(
  type: string | null,
  ticket: string,
  env: {
    domain?: string;
    recoveryPath?: string;
    verifyPath?: string;
  } = {
    domain: import.meta.env.FORTKNOX_AUTH0_DOMAIN,
    recoveryPath: import.meta.env.FORTKNOX_AUTH0_RECOVERY_TICKET_PATH,
    verifyPath: import.meta.env.FORTKNOX_AUTH0_VERIFY_TICKET_PATH,
  },
): string | null {
  if (type === "email_change") return null;
  const domain = env.domain
    ?.trim()
    .replace(/^https?:\/\//, "")
    .replace(/\/+$/, "");
  if (!domain) return null;
  // An invite's ticket is a password-change ticket too (api.auth.service provision_invited_user).
  const path =
    type === "recovery" || type === "invite"
      ? env.recoveryPath || DEFAULT_RECOVERY_TICKET_PATH
      : env.verifyPath || DEFAULT_VERIFY_TICKET_PATH;
  return `https://${domain}${path.startsWith("/") ? path : `/${path}`}?ticket=${encodeURIComponent(ticket)}#`;
}

/** One `document.cookie` assignment per write, with the attributes the API chose (HttpOnly cannot be set here). */
export function cookieAssignments(answer: CallbackAnswer): string[] {
  const writes = answer.set_cookies.map((cookie) => {
    const parts = [
      `${cookie.name}=${encodeURIComponent(cookie.value)}`,
      `path=${cookie.path ?? "/"}`,
    ];
    if (typeof cookie.max_age === "number")
      parts.push(`max-age=${cookie.max_age}`);
    if (cookie.same_site) parts.push(`samesite=${cookie.same_site}`);
    if (cookie.secure) parts.push("secure");
    return parts.join("; ");
  });
  const deletes = answer.delete_cookies.map(
    (name) => `${name}=; path=/; max-age=0`,
  );
  return [...writes, ...deletes];
}

/**
 * Where the browser goes after the callback. The login page hands its own `next` (`returnTo`) through the callback,
 * because Accounted's password and BankID logins honoured it themselves (after the MFA step-up, which carried it as
 * /mfa/verify?returnTo=..., and after a settled invite, which won with '/'), while the callback route honoured only the
 * MCP consent destination. Recovery, invite and email-change answers are never overridden.
 */
export function callbackDestination(
  answer: CallbackAnswer,
  returnTo: string | null,
): string {
  const target = safeReturnTo(returnTo, "/");
  const redirect = answer.redirect;
  if (target === "/") return redirect;
  if (redirect === "/mfa/verify") {
    return `/mfa/verify?returnTo=${encodeURIComponent(target)}`;
  }
  if (isFixedAnswer(redirect)) return redirect;
  // A settled invite (a company invite sets the company cookie; a byrå-team invite clears the invite cookie) wins
  // over any destination, as Accounted's login went to '/' after acceptPendingInvite.
  if (
    answer.set_cookies.some((cookie) => cookie.name === "gnubok-company-id") ||
    answer.delete_cookies.includes("gnubok-invite-token")
  )
    return redirect;
  return target;
}
