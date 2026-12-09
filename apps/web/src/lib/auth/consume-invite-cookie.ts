/**
 * Shared consumption of the pre-auth invite cookie (port of Accounted's src/lib/auth/consume-invite-cookie.ts,
 * ported early by auth.api.01).
 *
 * The invite page drops the raw invite token into `gnubok-invite-token` before sending an invitee off to log in or
 * register. Every auth surface that can complete a session (login, register, MFA verify, the password-reset
 * handoff) picks that token back up and POSTs it to the team-accept route, otherwise the invitee lands in the app
 * without the membership they were invited to.
 *
 * The rule this helper exists to enforce: the cookie is deleted ONLY on a definitive outcome. The cookie is the only
 * copy the browser holds, so a network blip or a 500 must never destroy it. `/onboarding` and `/select-company`
 * re-run acceptance server-side from the surviving cookie, so a retained token is retried on the next page load.
 *
 * Retention does not widen the token's authority: its lifetime is bounded server-side by the invitation's
 * `expires_at` (INVITE_TTL_HOURS, api.auth.invite_ttl) and the single-use status transition, and acceptance is
 * re-authorized on every attempt.
 *
 * Fortknox: Accounted posted to its own origin's /api/team/accept with the session cookie. The API lives on its own
 * origin here and authenticates with the Auth0 bearer token, so the POST goes through the generated API client
 * (whose request interceptor adds the token) to POST /team/accept. Callers and tests may pass their own `post`.
 */

export const INVITE_COOKIE_NAME = "gnubok-invite-token";

export const ACCEPT_ENDPOINT = "/team/accept";

/** POST `body` as JSON to an API path; resolves with the HTTP status, rejects when the request never got an answer. */
export type InviteAcceptPost = (
  path: string,
  body: { token: string },
) => Promise<{ status: number }>;

/**
 * What POST /team/accept told us about the token's fate.
 *
 * - `accepted`    the invitee is a member of the company now.
 * - `spent`       the token is genuinely used up or invalid: it can never work.
 * - `wrong_email` the signed-in account is not the invited one. The invitation is untouched and still pending.
 * - `retryable`   nothing conclusive happened. The token is still live.
 *
 * `accepted` and `spent` are the only definitive outcomes, and therefore the only ones that may clear the cookie.
 */
export type InviteAcceptDisposition =
  | "accepted"
  | "spent"
  | "wrong_email"
  | "retryable";

/**
 * Map an HTTP status from POST /team/accept onto a disposition.
 *
 * | Status | Route meaning                          | Disposition   |
 * |--------|----------------------------------------|---------------|
 * | 2xx    | membership created, invite accepted    | accepted      |
 * | 409    | 'Du är redan medlem.'                  | accepted      |
 * | 400    | token missing, unknown, or not pending | spent         |
 * | 404    | invitation not found (GET shape)       | spent         |
 * | 410    | 'Inbjudan har gått ut.' (+ marked so)  | spent         |
 * | 403    | 'E-postadressen matchar inte...'       | wrong_email   |
 * | other  | 401 session race, 429, 5xx, proxy hiccup | retryable   |
 */
export function classifyInviteAcceptStatus(
  status: number,
): InviteAcceptDisposition {
  if (status >= 200 && status < 300) return "accepted";

  switch (status) {
    case 409:
      return "accepted";
    case 400:
    case 404:
    case 410:
      return "spent";
    case 403:
      return "wrong_email";
    default:
      return "retryable";
  }
}

/** Only a definitive disposition may destroy the token. */
export function isDefinitiveInviteDisposition(
  disposition: InviteAcceptDisposition,
): boolean {
  return disposition === "accepted" || disposition === "spent";
}

/** Non-success dispositions the caller has to surface to the user. */
export type InviteAcceptProblem = Exclude<InviteAcceptDisposition, "accepted">;

/** i18n keys (namespace `invite`) for each problem, so every auth surface renders the same wording. */
export const INVITE_PROBLEM_MESSAGE_KEYS: Record<
  InviteAcceptProblem,
  { title: string; body: string }
> = {
  retryable: { title: "accept_retry_title", body: "accept_retry_body" },
  wrong_email: {
    title: "accept_wrong_email_title",
    body: "accept_wrong_email_body",
  },
  spent: { title: "accept_spent_title", body: "accept_spent_body" },
};

export interface ConsumeInviteCookieResult {
  /** False when there was no invite to process: the caller keeps its normal flow. */
  attempted: boolean;
  /** Null only when `attempted` is false. */
  disposition: InviteAcceptDisposition | null;
  /** True when the invitee is now a member: land them in the app. */
  accepted: boolean;
  /** True when the token was removed from the browser. */
  cleared: boolean;
  /** Null on success; otherwise the message the caller must show. */
  problem: InviteAcceptProblem | null;
}

const NO_INVITE: ConsumeInviteCookieResult = {
  attempted: false,
  disposition: null,
  accepted: false,
  cleared: false,
  problem: null,
};

/**
 * Read the raw invite token from the cookie jar. Anchored on a cookie boundary so a differently-named cookie ending
 * in the same suffix cannot masquerade as the invite token.
 */
export function readInviteCookie(): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(
    new RegExp(`(?:^|;\\s*)${INVITE_COOKIE_NAME}=([^;]*)`),
  );
  const value = match?.[1];
  return value ? value : null;
}

/** Expire the invite cookie: path-scoped delete, no change to domain, samesite or secure. */
export function clearInviteCookie(): void {
  if (typeof document === "undefined") return;
  // biome-ignore lint/suspicious/noDocumentCookie: the cookie the invite page wrote; same attributes as Accounted.
  document.cookie = `${INVITE_COOKIE_NAME}=; path=/; max-age=0`;
}

/** The default transport: the generated API client, which carries the Auth0 bearer token. */
export const postWithApiClient: InviteAcceptPost = async (path, body) => {
  const { client } = await import("@/lib/client");
  const result = await client.post({
    url: path,
    body,
    headers: { "Content-Type": "application/json" },
  });
  if (!result.response)
    throw new Error("no response from the team-accept route");
  return { status: result.response.status };
};

/**
 * Read the pending invite token, try to accept it, and clear the cookie only if the outcome was definitive.
 *
 * Pass `token` explicitly when the caller already has it out of band (the invite page reads it from the route
 * params); the cookie is still cleared on a definitive outcome so a stale copy does not linger.
 */
export async function consumeInviteCookie(
  options: { token?: string | null; post?: InviteAcceptPost } = {},
): Promise<ConsumeInviteCookieResult> {
  const token = options.token ?? readInviteCookie();
  if (!token) return NO_INVITE;

  const post = options.post ?? postWithApiClient;
  let disposition: InviteAcceptDisposition;

  try {
    const res = await post(ACCEPT_ENDPOINT, { token });
    disposition = classifyInviteAcceptStatus(res.status);
  } catch (err) {
    // The request never reached the server, so the invitation is certainly still pending. Keep the token.
    console.error("[invite] acceptance request failed:", err);
    disposition = "retryable";
  }

  const cleared = isDefinitiveInviteDisposition(disposition);
  if (cleared) clearInviteCookie();

  return {
    attempted: true,
    disposition,
    accepted: disposition === "accepted",
    cleared,
    problem: disposition === "accepted" ? null : disposition,
  };
}
