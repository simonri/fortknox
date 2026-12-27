/// <reference types="vite/client" />

// Only these variables reach the browser bundle (envPrefix in vite.config.ts), so a server secret named
// FORTKNOX_* in the build's environment never does. Documented in apps/web/.env.example.
interface ImportMetaEnv {
  readonly FORTKNOX_API_BASE_URL?: string;
  readonly FORTKNOX_FRONTEND_URL?: string;
  readonly FORTKNOX_AUTH_MODE?: "auth0" | "dev";
  readonly FORTKNOX_DEV_USER_EMAIL?: string;
  readonly FORTKNOX_AUTH0_DOMAIN?: string;
  readonly FORTKNOX_AUTH0_CLIENT_ID?: string;
  readonly FORTKNOX_AUTH0_AUDIENCE?: string;
  // The namespace of the post-login Action's access-token claims (the API's FORTKNOX_AUTH0_CLAIMS_NAMESPACE).
  readonly FORTKNOX_AUTH0_CLAIMS_NAMESPACE?: string;
  // The paths of Auth0's ticket pages on the tenant domain (Classic and New Universal Login differ).
  readonly FORTKNOX_AUTH0_RECOVERY_TICKET_PATH?: string;
  readonly FORTKNOX_AUTH0_VERIFY_TICKET_PATH?: string;
  // "true" on a self-hosted deployment (Accounted's NEXT_PUBLIC_SELF_HOSTED): no analytics, among other things.
  readonly FORTKNOX_SELF_HOSTED?: string;
  // "true" when every hosted user must enrol MFA (Accounted's NEXT_PUBLIC_REQUIRE_MFA; the API reads its own
  // FORTKNOX_REQUIRE_MFA). Ignored on a self-hosted deployment.
  readonly FORTKNOX_REQUIRE_MFA?: string;
  // "true" when BankID (TIC Identity API) is offered (Accounted's NEXT_PUBLIC_BANKID_ENABLED; the API reads its own
  // FORTKNOX_BANKID_ENABLED). Ignored on a self-hosted deployment.
  readonly FORTKNOX_BANKID_ENABLED?: string;
  // "true" when security keys (WebAuthn) are offered as a second factor (Accounted's NEXT_PUBLIC_WEBAUTHN_MFA_ENABLED).
  // Ignored on a self-hosted deployment.
  readonly FORTKNOX_WEBAUTHN_MFA_ENABLED?: string;
  // PostHog project token (public). Unset: analytics stays off.
  readonly FORTKNOX_POSTHOG_PROJECT_TOKEN?: string;
  // Cloudflare Turnstile public site key (RULINGS ruling 7). Unset: the challenge stays off.
  readonly FORTKNOX_TURNSTILE_SITE_KEY?: string;
  // The origin of the redirect_uri registered with Skatteverket, when it is not the web app's own. Unset: only that one.
  readonly FORTKNOX_SKV_OAUTH_BASE_URL?: string;
  // The deploy's build id (Accounted's NEXT_PUBLIC_BUILD_ID), compared with the API's /version. Unset: no check.
  readonly FORTKNOX_BUILD_ID?: string;
  // Operator-set system notice deadline, an ISO timestamp with an offset (Accounted's
  // NEXT_PUBLIC_SYSTEM_NOTICE_UNTIL). Unset or past: no banner.
  readonly FORTKNOX_SYSTEM_NOTICE_UNTIL?: string;
  // Comma-separated enabled integration ids (Accounted's extensions.config.json; the API reads the same variable).
  // Unset: the 16 Accounted shipped. Empty: the core-only build. Read by lib/extensions/enabled-extensions.ts.
  readonly FORTKNOX_INTEGRATIONS_ENABLED?: string;
  // "true" to switch on pågående arbeten (K3 kapitel 23), the finance lease register (K3 kapitel 20) and the monthly
  // currency revaluation (Accounted's NEXT_PUBLIC_*_ENABLED; the API reads its own variables of the same names).
  readonly FORTKNOX_CONTRACT_REVENUE_ENABLED?: string;
  readonly FORTKNOX_FINANCE_LEASE_ENABLED?: string;
  readonly FORTKNOX_FX_MONTHLY_REVALUATION_ENABLED?: string;
  // "true" to switch on the reminders for overdue customer invoices (Accounted's NEXT_PUBLIC_REMINDERS_SENDING_ENABLED;
  // the API reads its own variable of the same name).
  readonly FORTKNOX_REMINDERS_SENDING_ENABLED?: string;
  // "true" when a K3 årsredovisning may be locked and filed on paper (Accounted's NEXT_PUBLIC_K3_ARSREDOVISNING_ENABLED;
  // the API reads its own variable of the same name).
  readonly FORTKNOX_K3_ARSREDOVISNING_ENABLED?: string;
  // "true" when digital filing with Bolagsverket is released (Accounted's NEXT_PUBLIC_BOLAGSVERKET_FILING_ENABLED; the
  // API reads its own variable of the same name).
  readonly FORTKNOX_BOLAGSVERKET_FILING_ENABLED?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
