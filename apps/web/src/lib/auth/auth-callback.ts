/**
 * The browser half of Accounted's GET /auth/callback (src/app/(auth)/auth/callback/route.ts), which the web app's
 * /auth/callback page runs (DECISIONS 2026-11-16 auth.api.01: the API's POST /auth/callback keeps everything that
 * followed the sign-in and answers where to go and which cookies to write).
 *
 * Two things stay in the browser:
 * - A mail link whose token_hash is an Auth0 ticket (a password reset, an address verification) is sent on to the
 *   tenant's ticket page. Only `type=email_change` tokens are the API's own (FOLLOWUPS: auth switch-on).
 * - The answer's cookie writes are applied to document.cookie before the hard navigation, as the route's redirect
 *   response carried them.
 */

import { safeReturnTo } from "@/lib/auth/safe-return-to";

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
  const path =
    type === "recovery"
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
  if (redirect.startsWith("/mfa/verify")) return redirect;
  if (redirect.startsWith("/login") || redirect.startsWith("/reset-password"))
    return redirect;
  if (redirect.startsWith("/auth/email-change")) return redirect;
  // A company invite accepted from the cookie lands on '/', before any destination.
  if (answer.set_cookies.some((cookie) => cookie.name === "gnubok-company-id"))
    return redirect;
  return target;
}
