import os
from enum import StrEnum
from typing import Literal

from pydantic import Field, PostgresDsn, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
  development = "development"
  testing = "testing"
  production = "production"


class AuthMode(StrEnum):
  # Auth0 access tokens, verified against the tenant's JWKS.
  auth0 = "auth0"
  # `Authorization: Bearer dev:<email>` signs in as that email, no Auth0 needed. Only in development and testing.
  dev = "dev"


# Support both the prefixed (FORTKNOX_ENV, matching env_prefix) and bare (ENV) forms,
# and feed the result into Settings.ENV as its default so the env-file selection and
# the runtime environment can never disagree.
env = Environment(os.getenv("FORTKNOX_ENV") or os.getenv("ENV") or Environment.development)
env_file = ".env.testing" if env == Environment.testing else ".env"

file_extension = ".exe" if os.name == "nt" else ""


class Settings(BaseSettings):
  ENV: Environment = env
  # The deployed commit; empty outside a deploy.
  RELEASE: str = ""
  LOG_LEVEL: str = "DEBUG"
  # "true" puts the per-phase Server-Timing header on responses in production too (Accounted's
  # EXPOSE_TIMING_HEADERS, lib/observability/timing-headers.ts); outside production it is always on.
  EXPOSE_TIMING_HEADERS: str = ""
  # Observability sink tags (lib/observability/sink.ts): the release tag falls back to RELEASE, the environment tag
  # to ENV (Accounted's OBSERVABILITY_RELEASE / OBSERVABILITY_ENVIRONMENT).
  OBSERVABILITY_RELEASE: str = ""
  OBSERVABILITY_ENVIRONMENT: str = ""
  # Where /support/contact mail goes (lib/support.ts SUPPORT_RECIPIENT_EMAIL); empty falls back to the branding's
  # support address.
  SUPPORT_RECIPIENT_EMAIL: str = ""
  # "true" relays an agent's gnubok_feedback report to SUPPORT_RECIPIENT_EMAIL as a support ticket
  # (api.events.handlers.agent_feedback_relay; Accounted's AGENT_FEEDBACK_RELAY). Off unless both are set.
  AGENT_FEEDBACK_RELAY: str = ""
  # Whether new SIE imports are admitted (api.sie.job_submission.accepts_sie_jobs): hosted only while "true"; with
  # SELF_HOSTED unless "false".
  SIE_IMPORT_JOBS: str = ""
  # "true" stops the SIE import worker (api.sie.job_worker): admitted jobs wait where they are.
  SIE_IMPORT_WORKER_PAUSED: str = ""
  # "true" has an SIE import's verifikat logged per chunk in audit_log instead of per row.
  SIE_IMPORT_CHUNK_AUDIT: str = ""
  # Who gets the cron watch digest (api.events.cron.watch, Accounted's OPS_ALERT_RECIPIENTS), comma separated; empty
  # falls back to PEPPOL_ALERT_RECIPIENTS, then SUPPORT_RECIPIENT_EMAIL.
  OPS_ALERT_RECIPIENTS: str = ""
  PEPPOL_ALERT_RECIPIENTS: str = ""
  # Who gets the morning mail with the last 24 hours of Peppol traffic (api.invoices.peppol_daily_report), comma
  # separated; empty means no report.
  PEPPOL_DAILY_REPORT_RECIPIENTS: str = ""
  # Content Security Policy origins (lib/security/csp.ts cspOriginsFromEnv): the WebSocket origin when it is not
  # API_BASE_URL with http(s) made ws(s), and the Turnstile site key (Accounted's NEXT_PUBLIC_SUPABASE_WS_URL and
  # NEXT_PUBLIC_TURNSTILE_SITE_KEY).
  CSP_WS_URL: str | None = None  # unset derives it; an explicit empty value stays empty, as `??` keeps ''
  TURNSTILE_SITE_KEY: str = ""
  # Turnstile secret (Accounted kept it in Supabase Auth): POST /auth/signup and /auth/password-reset verify the
  # browser's token with it before calling Auth0. Empty: the check is off (api.auth.turnstile).
  TURNSTILE_SECRET_KEY: str = ""

  CORS_ORIGINS: list[str] = Field(
    default=[
      "http://localhost:5173",
      "http://127.0.0.1:5173",
      "http://localhost:3000",
      "http://127.0.0.1:3000",
      "http://localhost:3001",
      "http://127.0.0.1:3001",
    ]
  )
  FRONTEND_BASE_URL: str = Field(default="http://localhost:3001")
  # Public URL of this API, used to build OAuth redirect URIs.
  API_BASE_URL: str = Field(default="http://127.0.0.1:8100")

  # Fernet key (`Fernet.generate_key()`) encrypting third-party credentials at rest.
  CREDENTIALS_ENCRYPTION_KEY: str = ""

  # Redis
  REDIS_HOST: str = "127.0.0.1"
  REDIS_PORT: int = 6389
  REDIS_DB: int = 0

  # Database
  POSTGRES_USER: str = ""
  POSTGRES_PASSWORD: str = Field(default="")
  POSTGRES_HOST: str = "127.0.0.1"
  POSTGRES_PORT: int = 5442
  POSTGRES_DB: str = Field(default="fortknox")

  DATABASE_POOL_SIZE: int = Field(default=5)
  DATABASE_SYNC_POOL_SIZE: int = Field(default=1)
  DATABASE_POOL_RECYCLE_SECONDS: int = Field(default=600)  # 10 minutes
  DATABASE_COMMAND_TIMEOUT_SECONDS: int = Field(default=30)

  # Bulk jobs spread settings
  BULK_JOBS_SPREAD_THRESHOLD: int = 50
  BULK_JOBS_SPREAD_TARGET_DELAY_MS: int = 200
  BULK_JOBS_SPREAD_MIN_DELAY_MS: int = 50
  BULK_JOBS_SPREAD_MAX_MS: int = 300_000

  # Sentry
  SENTRY_DSN: str | None = None

  AUTH_MODE: AuthMode = AuthMode.auth0

  # Auth0
  AUTH0_DOMAIN: str = ""
  AUTH0_AUDIENCE: str = ""
  AUTH0_ALGORITHMS: list[str] = ["RS256"]
  # The Auth0 applications (the web app) whose tokens the web API accepts. Anyone can register an app in the
  # tenant (dynamic client registration, for MCP), and without this list a token such an app obtains for the web
  # API's audience would pass. Empty: any app, with a warning in production.
  AUTH0_CLIENT_IDS: list[str] = []

  # MCP server. Public URL of the /mcp endpoint exactly as users enter it in
  # Claude; it is also the identifier of the Auth0 API that MCP tokens target.
  MCP_RESOURCE_URL: str = "http://localhost:8100/mcp"

  # OpenRouter (LLM features)
  OPENROUTER_API_KEY: str = ""
  OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"

  # AI layer (api.ai.config). Kept as raw strings and parsed on every call, as Accounted read process.env: a
  # garbage or non-positive number falls back to its default instead of failing the boot.
  #   AI_PROVIDER              openrouter | openai-compatible (else auto-detect)
  #   AI_BASE_URL / AI_API_KEY an OpenAI-compatible endpoint (a Swedish provider or a local model), key optional
  #   AI_MODEL                 default model id for every tier; AI_<TIER>_MODEL per-tier overrides
  #   AI_EXTRACTION_MAX_TOKENS output cap for document extraction (default 8192)
  #   AI_VISION                OpenAI-compatible only: the configured models accept images (default true)
  #   AI_STRICT_JSON           OpenAI-compatible only: response_format json_schema (default false)
  #   AI_PDF_MODE              native | rasterize (default native on OpenRouter, rasterize elsewhere)
  #   AI_PDF_MAX_PAGES         pages rasterized per PDF (default 4)
  #   AI_PDF_RASTERIZER_BIN    poppler's pdftoppm (default from PATH)
  #   AI_CALL_TIMEOUT_SECONDS  how long one structured answer or one document reading may take, retries included
  #                              (default 120; api.ai.call_limit). A slow local model may need more; a scheduled run
  #                              still ends its calls at its own stop.
  AI_PROVIDER: str = ""
  AI_BASE_URL: str = ""
  AI_API_KEY: str = ""
  AI_MODEL: str = ""
  AI_ASSISTANT_MODEL: str = ""
  AI_HEAVY_MODEL: str = ""
  AI_EXTRACTION_MODEL: str = ""
  AI_CHEAP_MODEL: str = ""
  AI_EXTRACTION_MAX_TOKENS: str = ""
  AI_VISION: str = ""
  AI_STRICT_JSON: str = ""
  AI_PDF_MODE: str = ""
  AI_PDF_MAX_PAGES: str = ""
  AI_PDF_RASTERIZER_BIN: str = ""
  AI_CALL_TIMEOUT_SECONDS: str = ""

  # Self-hosted deployment (Accounted's NEXT_PUBLIC_SELF_HOSTED): disables forced MFA, session timeouts, analytics
  # and the entitlement paywall, and lifts the hosted upload ceiling. On only for exactly "true" (flagEnabled).
  SELF_HOSTED: str = ""
  # Hosted only: users without a verified factor must enrol one (Accounted's NEXT_PUBLIC_REQUIRE_MFA, lib/auth/mfa.ts).
  # A user who has a factor is stepped up to AAL2 whatever this says. On only for exactly "true".
  REQUIRE_MFA: str = ""
  # BankID through TIC's Identity API (Accounted's NEXT_PUBLIC_BANKID_ENABLED; never on a self-hosted deployment),
  # and the 32-byte hex AES-256-GCM key personnummer are encrypted with in bankid_identities.personal_number_enc.
  BANKID_ENABLED: str = ""
  BANKID_ENCRYPTION_KEY: str = ""
  # TIC's Identity API (Accounted's TIC_IDENTITY_API_URL and TIC_IDENTITY_API_KEY). Empty url: https://id.tic.io/api/v1.
  TIC_IDENTITY_API_URL: str = ""
  TIC_IDENTITY_API_KEY: str = ""
  # TIC's company register (Lens) through our proxy, which adds the API key: its URL (empty: lookups are off) and the secret each request
  # carries in x-proxy-secret. Then the call budget (api.company_lookup.tic_budget; empty or not a number: the default): the calls of one
  # quota cycle (3000), the day of the month it resets (22), the calls kept for onboarding's lookup (500), each other purpose's cap
  # (1200, 600, 300, 200, 200), the MCP lookups of one API key per day (20) and the shared response cache's hours (24).
  TIC_API_PROXY_URL: str = ""
  TIC_API_PROXY_SECRET: str = ""
  TIC_MONTHLY_CALL_BUDGET: str = ""
  TIC_BUDGET_CYCLE_DAY: str = ""
  TIC_BUDGET_ONBOARDING_RESERVE: str = ""
  TIC_BUDGET_CAP_COMPOSER: str = ""
  TIC_BUDGET_CAP_REFRESH: str = ""
  TIC_BUDGET_CAP_MCP_LOOKUP: str = ""
  TIC_BUDGET_CAP_PROFILE: str = ""
  TIC_BUDGET_CAP_OTHER: str = ""
  TIC_MCP_LOOKUP_DAILY_PER_KEY: str = ""
  TIC_CACHE_TTL_HOURS: str = ""
  # Signs the one-minute assertion a completed BankID login is exchanged for an Auth0 session with
  # (api.company_lookup.tic.session_exchange). Empty: BankID login is refused outside development and testing.
  BANKID_LOGIN_ASSERTION_SECRET: str = ""
  # The namespace of the custom claims the Auth0 post-login Action adds to access tokens (app_metadata, the
  # authentication methods), as Auth0 requires for non-standard claims.
  AUTH0_CLAIMS_NAMESPACE: str = "https://fortknox.example/"
  # Auth0 Management API (machine-to-machine app with read:users, update:users, delete:users, create:user_tickets and the
  # authentication-method scopes): password and email writes, bans, factor lookups. Empty: the in-memory identity
  # provider, which development and tests use.
  AUTH0_MGMT_CLIENT_ID: str = ""
  AUTH0_MGMT_CLIENT_SECRET: str = ""
  # Shared secret for a scheduler that still calls in over HTTP (Accounted's CRON_SECRET, api.auth.cron); the
  # APScheduler/Dramatiq crons do not use it.
  CRON_SECRET: str = ""
  # Standard Webhooks secret ("v1,whsec_<base64>") the auth-mail sender signs POST /auth/email-hook with (Accounted's
  # SUPABASE_SEND_EMAIL_HOOK_SECRET; in Fortknox the Auth0 custom email provider Action). Empty: the hook answers 500.
  AUTH_EMAIL_HOOK_SECRET: str = ""
  # Session idle/absolute timeouts (api.auth.session_timeout; Accounted's NEXT_PUBLIC_SESSION_* and
  # SESSION_TIMEOUT_SECRET). Kept as raw strings and parsed per call, as Accounted read process.env: a garbage value
  # falls back to the default. Empty secret: the timeout state is never persisted, so the feature is off.
  SESSION_IDLE_TIMEOUT_MS: str | None = None
  SESSION_ABSOLUTE_TIMEOUT_MS: str | None = None
  SESSION_WARNING_MS: str | None = None
  SESSION_TIMEOUT_FORCE_ALL: str = ""
  SESSION_TIMEOUT_SECRET: str = ""

  # PostHog (hosted only; api.common.analytics). The project token is public; the secret API key is not and only
  # signs identity hashes for PostHog Support.
  POSTHOG_PROJECT_TOKEN: str = ""
  POSTHOG_HOST: str = "https://eu.i.posthog.com"
  POSTHOG_SECRET_API_KEY: str = ""
  # Erasing a deleted account's person at PostHog (api.common.analytics.delete_person): a personal API key with
  # person:write and the project id; both unset skips the erasure with a warning. The app host is the REST API's, not
  # the ingestion host (empty: the EU cloud).
  POSTHOG_PERSONAL_API_KEY: str = ""
  POSTHOG_PROJECT_ID: str = ""
  POSTHOG_APP_HOST: str = ""

  # Grants (api.agent.grants): company rules that let an agent book a known counterparty without waiting for a person. Off turns the whole
  # feature off: nothing is suggested, accepted or applied; revoking and pausing stay possible.
  GRANT_SUGGESTIONS: bool = False

  # Worker
  WORKER_MAX_RETRIES: int = 20
  WORKER_MIN_BACKOFF_MILLISECONDS: int = 2_000

  # Outgoing mail. The local stack's Mailpit catches everything on 1035 (its inbox is at http://127.0.0.1:8035).
  SMTP_HOST: str = "127.0.0.1"
  SMTP_PORT: int = 1035
  SMTP_USERNAME: str = ""
  SMTP_PASSWORD: str = ""
  # Implicit TLS (port 465), Accounted's SMTP_SECURE. Without it the session must upgrade with STARTTLS before AUTH
  # and mail (SMTP_REQUIRE_TLS, default on outside development and testing, where Mailpit speaks plaintext); false
  # only for a plaintext LAN relay.
  SMTP_USE_TLS: bool = False
  SMTP_REQUIRE_TLS: bool | None = None
  # False accepts a relay's self-signed certificate (LAN relays only).
  SMTP_TLS_REJECT_UNAUTHORIZED: bool = True
  MAIL_FROM: str = "Fortknox <noreply@fortknox.example>"
  # The shared inbound mail domain (Accounted's RESEND_INBOUND_DOMAIN); no tenant may send as it or a subdomain.
  MAIL_INBOUND_DOMAIN: str = ""
  # Who sends outgoing mail (api.mailer.provider, Accounted's EMAIL_PROVIDER): "resend" or "smtp"; empty: Resend when
  # RESEND_API_KEY is set, else SMTP.
  EMAIL_PROVIDER: str = ""
  # Resend: the API key (outgoing mail, company sending domains, received mail in api.supplier_invoices.resend_inbound)
  # and the Svix secrets of its two webhooks, the invoice inbox's /inbound and the email extension's /delivery-status.
  RESEND_API_KEY: str = ""
  RESEND_INBOUND_WEBHOOK_SECRET: str = ""
  RESEND_DELIVERY_WEBHOOK_SECRET: str = ""

  # Uploaded files (attachments, invoices) go to an S3-compatible bucket
  # (MinIO in the local stack); without one, development and tests use a
  # local folder. Production refuses uploads until the bucket is set up, since
  # a container's own disk is lost on every deploy.
  STORAGE_ENDPOINT_URL: str = ""
  STORAGE_BUCKET: str = ""
  STORAGE_ACCESS_KEY_ID: str = ""
  STORAGE_SECRET_ACCESS_KEY: str = ""
  # Signs the documents bucket's Supabase-shaped signed URLs (api.bookkeeping.documents_bucket). Unset outside
  # production: a per-process random key. Unset in production: no signed URLs.
  STORAGE_SIGNING_SECRET: str = ""
  FILES_DIR: str = Field(default="./data")

  # Tenancy flags (api.companies), each on only for exactly "true" (flagEnabled), read at call time:
  #   MULTI_USER_SEAT_GATE        re-arms the owner-only multi-user dormancy rule on a hosted instance (off by default)
  #   IDEELL_FORENING_ENABLED     a new company may be an ideell förening (Accounted's NEXT_PUBLIC_IDEELL_FORENING_ENABLED)
  #   EKONOMISK_FORENING_ENABLED  ... an ekonomisk förening (NEXT_PUBLIC_EKONOMISK_FORENING_ENABLED)
  #   BOSTADSRATTSFORENING_ENABLED ... a bostadsrättsförening (NEXT_PUBLIC_BOSTADSRATTSFORENING_ENABLED)
  #   PROFILES_APPLY_ON_SIGNUP    public signup applies the profile derived from the legal form (`true` or `1`; off by default)
  #   AUTH_SIGNUPS_DISABLED       public signup is off: a company invite provisions the invitee's account first
  #   FORCE_PAYWALL               runs the real entitlement gate in development (wins over the dev bypass)
  #   DISABLE_PAYWALL             the explicit all-on escape hatch for a local production build; never hosted
  MULTI_USER_SEAT_GATE: str = ""
  # Fortknox is free (docs/port/RULINGS.md 17): every company holds every paid capability and nothing is metered. A
  # module a company switched off stays off, a self-host still needs its connector key, and FORCE_PAYWALL wins.
  EVERYTHING_FREE: bool = True
  # The priced services the monthly statements bill (Accounted's USAGE_BILLING_KINDS): comma-separated usage kinds, or *
  # for every priced one. Empty bills nothing (api.billing.service.billed_usage_kinds).
  USAGE_BILLING_KINDS: str = ""
  # Former extensions (api.integrations, PLAN 4.8), Accounted's extensions.config.json: a comma-separated list of the
  # enabled integration ids. Unset: the 16 Accounted's config enabled; empty: none (the core-only build CI also runs).
  INTEGRATIONS_ENABLED: str | None = None
  # The event outbox (api.events.consumer_index), read at call time as Accounted read process.env: EVENT_OUTBOX_MODE
  # "shadow" also enqueues each event for its outbox consumers (anything else is off), and EVENT_DELIVERY_WEBHOOKS
  # "outbox" moves the webhook fan-out from the emitting request to the outbox dispatcher (only with the mode shadow).
  EVENT_OUTBOX_MODE: str = ""
  EVENT_DELIVERY_WEBHOOKS: str = ""
  # The posting port's business events (api.bookkeeping.posting_mode), read at call time as Accounted read
  # POSTING_EVENTS: "shadow" records an event per posting and logs a failed one, "strict" stops the posting instead
  # (not to be enabled yet); anything else is off.
  POSTING_EVENTS: str = ""
  # The permission shadow (api.companies.member_permissions.shadow), read at call time as Accounted read
  # PERMISSIONS_SHADOW: "off" (any case, trimmed) switches it off; anything else, unset included, leaves it on.
  PERMISSIONS_SHADOW: str = ""
  # The per-integration runtime flag of the /extensions/ext dispatcher: the skatteverket routes answer 503
  # EXTENSION_DISABLED unless this is exactly "true" (Accounted's SKATTEVERKET_ENABLED).
  SKATTEVERKET_ENABLED: str = ""
  # The Skatteverket environment, "production"/"prod" or "test" (Accounted's SKATTEVERKET_ENV): the AGI XML size
  # ceiling is 300 MB in production and the stricter 100 MB test one otherwise (api.salary.agi.xml_generator).
  SKATTEVERKET_ENV: str = ""
  FORCE_PAYWALL: str = ""
  DISABLE_PAYWALL: str = ""
  IDEELL_FORENING_ENABLED: str = ""
  EKONOMISK_FORENING_ENABLED: str = ""
  BOSTADSRATTSFORENING_ENABLED: str = ""
  PROFILES_APPLY_ON_SIGNUP: str = ""
  AUTH_SIGNUPS_DISABLED: str = ""

  # White-label branding (api.companies.branding_config get_branding: defaults < these < register_branding_service),
  # Accounted's NEXT_PUBLIC_BRANDING_* / BRANDING_* env tier, read at call time; empty means unset. The app URL is
  # FRONTEND_BASE_URL (NEXT_PUBLIC_APP_URL). BRANDING_HIDDEN_NAV is a comma-separated href list, BRANDING_NAV_DENSITY
  # 'standard' or 'slim'. BRAND_DEV_DOMAIN makes localhost render that brands.domain (local development only).
  BRANDING_APP_NAME: str = ""
  BRANDING_APP_DESCRIPTION: str = ""
  BRANDING_LEGAL_ENTITY: str = ""
  BRANDING_SUPPORT_EMAIL: str = ""
  BRANDING_PRIVACY_EMAIL: str = ""
  BRANDING_SECURITY_EMAIL: str = ""
  BRANDING_AUTH_EMAIL_FROM: str = ""
  BRANDING_LOGO_PATH: str = ""
  BRANDING_FAVICON_PATH: str = ""
  BRANDING_APPLE_ICON_PATH: str = ""
  BRANDING_PWA_ICON_BASE: str = ""
  BRANDING_THEME_COLOR: str = ""
  BRANDING_MANIFEST_THEME_COLOR: str = ""
  BRANDING_MANIFEST_BG_COLOR: str = ""
  BRANDING_HIDDEN_NAV: str = ""
  BRANDING_NAV_DENSITY: str = ""
  BRAND_DEV_DOMAIN: str = ""

  # A self-host's own upstream credentials (api.companies.own_credentials). Any non-empty value means the instance
  # serves that connector capability itself, so the entitlement gate never connector-gates it. The banking,
  # skatteverket and invoicing modules read the same fields when they land (Accounted's unprefixed names).
  ENABLE_BANKING_PRIVATE_KEY_PRODUCTION: str = ""
  ENABLE_BANKING_PRIVATE_KEY: str = ""
  ENABLE_BANKING_APP_ID_PRODUCTION: str = ""
  ENABLE_BANKING_APP_ID: str = ""
  # Enable Banking API base URL (sandbox api.tilisy.com, production api.enablebanking.com) and the consent-expiry mail
  # switch (exactly "true" sends), Accounted's unprefixed names (banking).
  ENABLE_BANKING_API_URL_PRODUCTION: str = ""
  ENABLE_BANKING_API_URL: str = ""
  # The PSU type the bank list asks for when the caller names none ("business" when unset).
  ENABLE_BANKING_PSU_TYPE: str = ""
  BANK_CONSENT_EXPIRY_EMAILS: str = ""
  # Reading a bank through Open Payments (api.transactions.bank_feed_door), Accounted's OPENPAYMENTS_READING_COMPANY_IDS:
  # unset, nobody; comma-separated company ids, only those whatever their plan; `*`, every company on the paid plan.
  OPENPAYMENTS_READING_COMPANY_IDS: str = ""
  # Exactly "true": the seeded trial counts as a plan under `*`.
  OPENPAYMENTS_READING_TRIALS: str = ""
  # Comma-separated company ids that may connect a bank the coverage list holds back (api.transactions.bank_feed_coverage).
  OPENPAYMENTS_UNCOVERED_PILOT_COMPANY_IDS: str = ""
  # The Enable Banking to Open Payments switch campaign (api.transactions.bank_feed_switch_campaign): the deadline (an ISO
  # date) switches it on and closes Enable Banking to new connections, and past it the Enable Banking feed is over.
  # Unset means no campaign. SWITCH_MAILS exactly "true" lets it send mail.
  OPENPAYMENTS_SWITCH_DEADLINE: str = ""
  OPENPAYMENTS_SWITCH_MAILS: str = ""
  # The cloud backup destinations' OAuth clients (Accounted's names; api.backup.providers): a provider without both of its
  # values is shown as not available, and its schedules are not run.
  GOOGLE_CLIENT_ID: str = ""
  GOOGLE_CLIENT_SECRET: str = ""
  DROPBOX_APP_KEY: str = ""
  DROPBOX_APP_SECRET: str = ""
  # The name the Dropbox app was registered with, for a link straight to the company's folder; empty links to Apps/.
  DROPBOX_APP_FOLDER_NAME: str = ""
  # The connected mailboxes (api.mail.google_oauth), Accounted's names: an OAuth client of their own, in another Google
  # project than the cloud backup's, so one credential's rotation cannot break the other.
  GOOGLE_MAIL_CLIENT_ID: str = ""
  GOOGLE_MAIL_CLIENT_SECRET: str = ""
  # Who may start a new Gmail consent on hosted (api.mail.connect_gate): empty nobody, `*` everybody, else a
  # comma-separated list of company ids.
  GOOGLE_MAIL_CONNECT_COMPANY_IDS: str = ""
  # 32 bytes of hex sealing the mailbox tokens (api.mail.token_crypto); empty: a key derived from CREDENTIALS_ENCRYPTION_KEY.
  MAIL_TOKEN_ENCRYPTION_KEY: str = ""
  # Which companies Kivra and Billo are open to (api.notifications.digital_mailboxes.providers): empty nobody, `*` everybody, else a
  # comma-separated list of company ids.
  DIGITAL_MAILBOX_COMPANY_IDS: str = ""
  # Kivra's company match, asked before a company connects Kivra (api.notifications.digital_mailboxes.company_mailbox): the tenant
  # key it is made under. Empty: the question is not asked.
  KIVRA_MATCH_TENANT_KEY: str = ""
  # Kivra (api.notifications.digital_mailboxes.kivra), Accounted's names: sandbox unless "production"; the Tenant API client sends, the
  # Partner API client receives (with the onboarding link Kivra gives the partner), and the webhook secret signs its callbacks.
  KIVRA_ENVIRONMENT: str = ""
  KIVRA_CLIENT_ID: str = ""
  KIVRA_CLIENT_SECRET: str = ""
  KIVRA_PARTNER_CLIENT_ID: str = ""
  KIVRA_PARTNER_CLIENT_SECRET: str = ""
  KIVRA_ONBOARDING_URL: str = ""
  KIVRA_WEBHOOK_SECRET: str = ""
  # Billo (api.notifications.digital_mailboxes.billo), Accounted's names: sandbox unless "production"; the partner key receives, the
  # OAuth client sends, and the webhook is registered with the URL and secret (without them the cron alone reads the mailboxes).
  BILLO_ENVIRONMENT: str = ""
  BILLO_PARTNER_API_KEY: str = ""
  BILLO_SENDER_CLIENT_ID: str = ""
  BILLO_SENDER_CLIENT_SECRET: str = ""
  BILLO_WEBHOOK_URL: str = ""
  BILLO_WEBHOOK_SECRET: str = ""
  # The WhatsApp receipt channel (api.whatsapp), Accounted's names: Meta's Cloud API token and phone number id, the app secret
  # that signs the webhook, the subscription handshake's token, the pepper of the phone hashes, 32 bytes of hex sealing the phone
  # numbers, and the number of the wa.me link (empty: asked of Meta).
  WHATSAPP_ACCESS_TOKEN: str = ""
  WHATSAPP_PHONE_NUMBER_ID: str = ""
  WHATSAPP_APP_SECRET: str = ""
  WHATSAPP_VERIFY_TOKEN: str = ""
  WHATSAPP_PHONE_HASH_KEY: str = ""
  WHATSAPP_PHONE_ENCRYPTION_KEY: str = ""
  WHATSAPP_PUBLIC_NUMBER: str = ""
  # The migration connections (api.migration_providers), Accounted's names. The redirect overrides let a development
  # environment route an OAuth login through one registered URI; empty means the web app's callback page. WINT is offered
  # only when WINT_MIGRATION_ENABLED is exactly "true". BJORN_LUNDEN_ACTIVATION_KEY is the integration key Björn Lundén
  # issued for the Lundify activation; empty keeps the manual User-Key field only. FORTNOX_DOCUMENT_SCOPES_APPROVED says
  # whether the registered Fortnox app may ask for Arkivplats and Koppla filer (empty means yes), and
  # FORTNOX_ASSET_SCOPES_APPROVED whether it may ask for the asset register (empty means no). The client ids and secrets
  # are the registered apps' (api.migration_providers.provider_oauth).
  FORTNOX_CLIENT_ID: str = ""
  FORTNOX_CLIENT_SECRET: str = ""
  FORTNOX_REDIRECT_URI: str = ""
  FORTNOX_DOCUMENT_SCOPES_APPROVED: str = ""
  FORTNOX_ASSET_SCOPES_APPROVED: str = ""
  VISMA_CLIENT_ID: str = ""
  VISMA_CLIENT_SECRET: str = ""
  VISMA_REDIRECT_URI: str = ""
  WINT_MIGRATION_ENABLED: str = ""
  BJORN_LUNDEN_CLIENT_ID: str = ""
  BJORN_LUNDEN_CLIENT_SECRET: str = ""
  BJORN_LUNDEN_ACTIVATION_KEY: str = ""
  SKATTEVERKET_OAUTH2_CLIENT_ID: str = ""
  SKATTEVERKET_APIGW_CLIENT_ID: str = ""
  # The webshop integrations (api.stripe_payments, api.shopify, api.woocommerce, api.zettle), Accounted's unprefixed
  # names; empty means the integration is not configured. The platform's Stripe key (shared with billing) and its Connect
  # client id, the key each integration's stored credentials are encrypted with, and Zettle's OAuth client.
  STRIPE_SECRET_KEY: str = ""
  STRIPE_CONNECT_CLIENT_ID: str = ""
  SHOPIFY_CREDENTIALS_ENCRYPTION_KEY: str = ""
  WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY: str = ""
  ZETTLE_CLIENT_ID: str = ""
  ZETTLE_CLIENT_SECRET: str = ""
  ZETTLE_CREDENTIALS_ENCRYPTION_KEY: str = ""
  # The rest of the Skatteverket module's environment (api.skatteverket), Accounted's unprefixed names, read at call
  # time; empty means unset. The secrets of the two pairs above, the key the stored BankID tokens are encrypted with,
  # and the base URLs (https; unset: Skatteverket's test service).
  SKATTEVERKET_OAUTH2_CLIENT_SECRET: str = ""
  SKATTEVERKET_APIGW_CLIENT_SECRET: str = ""
  SKATTEVERKET_TOKEN_ENCRYPTION_KEY: str = ""
  SKATTEVERKET_OAUTH_BASE_URL: str = ""
  # Accounted's NEXT_PUBLIC_SKV_OAUTH_BASE_URL: the origin of the redirect_uri registered with Skatteverket, when it is
  # not FRONTEND_BASE_URL. Registration changes there are slow.
  SKV_OAUTH_BASE_URL: str = ""
  SKATTEVERKET_API_BASE_URL: str = ""
  SKATTEVERKET_AGD_INLAMNING_API_BASE_URL: str = ""
  SKATTEVERKET_AGD_PERIOD_API_BASE_URL: str = ""
  SKATTEVERKET_SKATTEKONTO_API_BASE_URL: str = ""
  SKATTEVERKET_OMBUD_API_BASE_URL: str = ""
  # Kill switch: 'true', '1' or 'yes' refuses every call to Skatteverket with one Swedish message.
  SKATTEVERKET_DISABLED: str = ""
  # The system (organisation certificate) flow: 'off' (default), 'shadow' or 'on'; 'mtls' (default), 'private_key_jwt'
  # or 'stub'. The certificate, its key and an optional CA are base64-encoded PEM.
  SKATTEVERKET_SYSTEM_AUTH_MODE: str = ""
  SKATTEVERKET_SYSTEM_AUTH_MECHANISM: str = ""
  SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL: str = ""
  SKATTEVERKET_SYSTEM_CLIENT_ID: str = ""
  SKATTEVERKET_SYSTEM_CLIENT_SECRET: str = ""
  # Unset: 'ska momsdeklaration obr'.
  SKATTEVERKET_SYSTEM_SCOPES: str = ""
  # The system application's own gateway keys; both or neither (then the shared pair is used).
  SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID: str = ""
  SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET: str = ""
  SKATTEVERKET_SYSTEM_CERT_PEM_B64: str = ""
  SKATTEVERKET_SYSTEM_KEY_PEM_B64: str = ""
  SKATTEVERKET_SYSTEM_KEY_PASSPHRASE: str = ""
  SKATTEVERKET_SYSTEM_CA_PEM_B64: str = ""
  # The org number companies appoint as ombud, and overrides of the two register role codes asked for.
  SKATTEVERKET_OMBUD_ORG_NUMBER: str = ""
  SKATTEVERKET_OMBUD_ROLL_LASOMBUD: str = ""
  SKATTEVERKET_OMBUD_ROLL_MOMS: str = ""
  # The connector (Accounted Connect): the instance's key (GNUBOK_CONNECTOR_KEY), the service's https URL
  # (GNUBOK_CONNECT_URL; unset: https://connect.accounted.se) and the company ids whose Skatteverket traffic goes
  # through it although this instance has credentials of its own (comma-separated).
  CONNECTOR_KEY: str = ""
  CONNECT_URL: str = ""
  CONNECT_SKV_CANARY_COMPANIES: str = ""
  QVALIA_API_KEY: str = ""
  QVALIA_PARTNER_REG_NO: str = ""
  # The rest of the Qvalia Access Point adapter's environment (api.invoices.transports.qvalia.read_qvalia_config_from_env),
  # Accounted's unprefixed names: base URL (https only), sending account (defaults to the partner number), auth scheme
  # ('apikey' or the bare key), the webhook shared secret and its header, and the HMAC webhook signing secret.
  QVALIA_BASE_URL: str = ""
  QVALIA_ACCOUNT_REG_NO: str = ""
  QVALIA_AUTH_SCHEME: str = ""
  QVALIA_WEBHOOK_SECRET: str = ""
  QVALIA_WEBHOOK_HEADER: str = ""
  QVALIA_WEBHOOK_SIGNING_SECRET: str = ""
  # The registered Peppol Access Point adapter the product may send through (Accounted's PEPPOL_TRANSPORT_PROVIDER,
  # api.invoices.peppol_transport): unset lets only a registered connector transport through.
  PEPPOL_TRANSPORT_PROVIDER: str = ""
  # How many companies may publish a receiving identifier through our provider account (Accounted's
  # PEPPOL_RECEIVING_MAX_REGISTRATIONS, read at call time by api.invoices.peppol_registration): unset or not a
  # non-negative integer means no cap (self-hosted with an own provider account).
  PEPPOL_RECEIVING_MAX_REGISTRATIONS: str = ""

  # Documents crons (api.documents.jobs), read at call time as Accounted read process.env: the integrity verify
  # batch (DOCUMENT_VERIFY_BATCH_SIZE, default 200 when unset or not a number) and the vision pages per company and
  # day the read backfill may spend on history (ARKIV_BACKFILL_PAGES_PER_DAY, default 0: text layers only).
  DOCUMENT_VERIFY_BATCH_SIZE: str = ""
  ARKIV_BACKFILL_PAGES_PER_DAY: str = ""
  # The model tier that reads history (api.documents.read.lanes): `cheap` moves it to the cheap tier, anything else
  # (unset included) keeps the extraction tier (Accounted's ARKIV_HISTORY_READER_TIER).
  ARKIV_HISTORY_READER_TIER: str = ""
  # Arkiv's rollouts (api.arkiv.flag, Accounted's names): the companies with the Dokument section in the app, and the
  # companies with the brain (extraction, facts, agreements, findings). `*` for every company, else comma-separated
  # company ids; unset is nobody.
  ARKIV_COMPANY_IDS: str = ""
  ARKIV_BRAIN_COMPANY_IDS: str = ""

  # The new Inkorg page's rollout (api.documents.inkorg_flag, Accounted's INKORG_V2_COMPANY_IDS): `*` for every
  # company, else comma-separated company ids, matched as written; unset is nobody.
  INKORG_V2_COMPANY_IDS: str = ""

  # The booking screen at /bokfor (api.common.switches.booking_screen_switch): `*` opens it for every company, a
  # comma-separated list of company ids for those only; unset is nobody.
  BOOKING_SCREEN_COMPANY_IDS: str = ""

  # The receipt hunt (api.expenses.receipt_hunt), read at call time as Accounted read process.env: the companies the
  # nightly actor hunts (RECEIPT_HUNT_COMPANY_IDS, comma-separated; unset hunts nobody), the adjudicator's model
  # (RECEIPT_HUNT_MODEL_ID; unset uses the extraction tier's model, AI_EXTRACTION_MODEL, then AI_MODEL, then the
  # default reading model) and the per-run caps on receipts fetched and mails read (RECEIPT_HUNT_MAX_RECEIPTS, default 25;
  # RECEIPT_HUNT_MAX_MAILS, default 40; a value that is not a positive number keeps the default).
  RECEIPT_HUNT_COMPANY_IDS: str = ""
  RECEIPT_HUNT_MODEL_ID: str = ""
  RECEIPT_HUNT_MAX_RECEIPTS: str = ""
  RECEIPT_HUNT_MAX_MAILS: str = ""

  # SCB:s företagsregister (api.parties.scb.config), Accounted's SCB_API_CERT_PFX_BASE64 / SCB_API_CERT_PASSWORD /
  # SCB_API_BASE_URL: the client certificate SCB issues, base64, and its password; empty means not configured.
  SCB_API_CERT_PFX_BASE64: str = ""
  SCB_API_CERT_PASSWORD: str = ""
  SCB_API_BASE_URL: str = ""
  # The counterpart resolver's kill switch (api.parties.resolver.run), Accounted's COUNTERPARTY_RESOLVER_MODE:
  # 'off' (any case) turns it off, anything else (unset included) is 'act'.
  COUNTERPARTY_RESOLVER_MODE: str = ""
  # The vendor-logo cron fetches vendors' icons from their own websites. On for `1` or `true`; unset, no site is contacted.
  VENDOR_LOGOS_FETCH: str = ""
  # Autogiro's rollout (api.invoices.autogiro_flag): comma-separated company ids as written, `*` for every company; empty is
  # nobody.
  AUTOGIRO_COMPANY_IDS: str = ""
  # The send order on Utskick (api.invoices.rollouts): comma-separated user ids, `*` for every user; empty is nobody. A
  # company with a saved order sees it either way.
  INVOICE_SEND_ORDER_USER_IDS: str = ""
  # Collections (api.invoices.collections_flags): the kill switch for new work, the companies it is open to (comma-separated
  # ids as written, `*` for every company), the daily batch and delivery through the provider. On for 1 or true; unset, off.
  COLLECTIONS_ENABLED: str = ""
  COLLECTIONS_PILOT_COMPANIES: str = ""
  COLLECTIONS_LADDER_ENABLED: str = ""
  COLLECTIONS_DELIVERY_ENABLED: str = ""
  # 1: new collections connections use the fake provider (never in production).
  COLLECTIONS_FAKE_ADAPTER: str = ""
  # Bank payments through the bank (api.transactions.payments.order_pilot), Accounted's OPENPAYMENTS_COMPANY_IDS: unset,
  # every company on a paid plan; comma-separated company ids, only those whatever their plan; `*`, every company.
  OPENPAYMENTS_COMPANY_IDS: str = ""
  # The premium Bankgiro lookups (api.transactions.payments.bankgiro_lookup), Accounted's OPENPAYMENTS_BANKGIRO_LOOKUP:
  # on only for exactly "true".
  OPENPAYMENTS_BANKGIRO_LOOKUP: str = ""
  # Bank ingest skips the matchers of a switched-off package (api.transactions.ingest_package_gate). On for `1` or `true`.
  INGEST_PACKAGE_GATING: str = ""

  # Rollout switches (api.common.switches), read at call time as Accounted read process.env (same names, FORTKNOX_
  # prefix). Per-company lists: unset or empty is nobody, `*` every company, else comma-separated company ids:
  #   AGENTS_PAGE_COMPANY_IDS (the Agenter page; unset is everyone outside hosted production, api.agent.skills.flag)
  #   AGENT_PICTURE_COMPANY_IDS, BOOKING_PRECEDENT_COMPANY_IDS, BOOKING_SCREEN_COMPANY_IDS, COMPANY_QUESTIONS_COMPANY_IDS
  #   BOLAGET_COMPANY_IDS (also opens commitments, the stock count and the loss carryforward; there `1`/`true` mean all)
  #   BOLAGET_REGISTERS_COMPANY_IDS (the Bolaget registers alone)
  #   SIGNING_ENABLED, SIGNING_ARSREDOVISNING_ENABLED (`1`, `true` or `*` for all)
  # On for `1` or `true` (any case, trimmed): CASH_PARTIAL_PAYMENTS_ENABLED, COUNTERPARTY_SETOFF_ENABLED,
  # CUSTOMER_LOSS_ENABLED. On only for exactly "true" (Accounted's NEXT_PUBLIC_*): CONTRACT_REVENUE_ENABLED,
  # FINANCE_LEASE_ENABLED, FX_MONTHLY_REVALUATION_ENABLED, REMINDERS_SENDING_ENABLED (api.invoices.reminders_enabled),
  # K3_ARSREDOVISNING_ENABLED (a K3 årsredovisning may be locked,
  # signed and filed on paper), K3_IXBRL_ENABLED (its iXBRL document; needs the former too), BOLAGSVERKET_FILING_ENABLED
  # (direct filing to Bolagsverket), FORMATION_SHAREHOLDER_AGREEMENT_ENABLED (the aktieägaravtal template of the formation
  # package; off until a lawyer has read it).
  # The Arelle service that validates an iXBRL document against the taxonomy: BOLAGSVERKET_ARELLE_VALIDATOR_URL and its bearer token
  # BOLAGSVERKET_ARELLE_VALIDATOR_TOKEN.
  # The Bolagsverket integration (api.company_lookup.bolagsverket): BOLAGSVERKET_ENV is test, accept or prod, the ceiling of what a
  # company may choose (unset is test). CLIENT_CERT and CLIENT_KEY are the organisationscertifikat and its key (PEM, or PEM in
  # base64), needed for accept and prod; CA is an optional CA chain of its own.
  # The built-in assistant: ASSISTANT_CHAT_ENABLED is on unless `false`/`0`/`off`/`no`; switched off, the companies in
  # ASSISTANT_CHAT_COMPANY_IDS keep it through ASSISTANT_CHAT_UNTIL (YYYY-MM-DD).
  # The signing seal: SIGNING_SEAL_P12_BASE64 (the PKCS#12 file, base64), SIGNING_SEAL_P12_PASSWORD and
  # SIGNING_SEAL_TSA_URLS (comma-separated http(s) timestamp authorities); all three or none.
  AGENTS_PAGE_COMPANY_IDS: str = ""
  AGENT_PICTURE_COMPANY_IDS: str = ""
  BOOKING_PRECEDENT_COMPANY_IDS: str = ""
  COMPANY_QUESTIONS_COMPANY_IDS: str = ""
  BOLAGET_COMPANY_IDS: str = ""
  BOLAGET_REGISTERS_COMPANY_IDS: str = ""
  SIGNING_ENABLED: str = ""
  SIGNING_ARSREDOVISNING_ENABLED: str = ""
  CASH_PARTIAL_PAYMENTS_ENABLED: str = ""
  COUNTERPARTY_SETOFF_ENABLED: str = ""
  CUSTOMER_LOSS_ENABLED: str = ""
  CONTRACT_REVENUE_ENABLED: str = ""
  FINANCE_LEASE_ENABLED: str = ""
  FX_MONTHLY_REVALUATION_ENABLED: str = ""
  REMINDERS_SENDING_ENABLED: str = ""
  FORMATION_SHAREHOLDER_AGREEMENT_ENABLED: str = ""
  K3_ARSREDOVISNING_ENABLED: str = ""
  K3_IXBRL_ENABLED: str = ""
  BOLAGSVERKET_FILING_ENABLED: str = ""
  BOLAGSVERKET_ENV: str = ""
  BOLAGSVERKET_CLIENT_CERT: str = ""
  BOLAGSVERKET_CLIENT_KEY: str = ""
  BOLAGSVERKET_CA: str = ""
  BOLAGSVERKET_ARELLE_VALIDATOR_URL: str = ""
  BOLAGSVERKET_ARELLE_VALIDATOR_TOKEN: str = ""
  ASSISTANT_CHAT_ENABLED: str = ""
  ASSISTANT_CHAT_COMPANY_IDS: str = ""
  ASSISTANT_CHAT_UNTIL: str = ""
  # The cron that reads unbooked transactions ahead of time; ASSISTANT_READS_MODE=off stops it.
  ASSISTANT_READS_MODE: str = ""
  ASSISTANT_READS_PER_RUN: int = 25
  ASSISTANT_READS_PER_COMPANY: int = 8
  ASSISTANT_READS_WINDOW_DAYS: int = 45
  ASSISTANT_READS_SAMPLES: int = 2
  # Comma-separated user ids that review shared instructions; empty closes the review queue.
  COMMUNITY_REVIEWER_USER_IDS: str = ""
  # A GitHub token for the hourly read of the community repository; empty reads it anonymously (a lower request limit).
  GITHUB_TOKEN: str = ""
  SIGNING_SEAL_P12_BASE64: str = ""
  SIGNING_SEAL_P12_PASSWORD: str = ""
  SIGNING_SEAL_TSA_URLS: str = ""

  model_config = SettingsConfigDict(env_prefix="FORTKNOX_", env_file_encoding="utf-8", case_sensitive=False, env_file=env_file, extra="allow")

  def get_postgres_dsn(self, driver: Literal["asyncpg", "psycopg2"]) -> str:
    return str(
      PostgresDsn.build(
        scheme=f"postgresql+{driver}",
        username=self.POSTGRES_USER,
        password=self.POSTGRES_PASSWORD,
        host=self.POSTGRES_HOST,
        port=self.POSTGRES_PORT,
        path=self.POSTGRES_DB,
      )
    )

  @property
  def redis_url(self) -> str:
    return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

  def is_environment(self, environments: set[Environment]) -> bool:
    return self.ENV in environments

  def is_testing(self) -> bool:
    return self.is_environment({Environment.testing})

  def is_development(self) -> bool:
    return self.is_environment({Environment.development})

  def is_self_hosted(self) -> bool:
    """Port of lib/env/public-flags.ts isSelfHosted (flagEnabled: on only for the exact string "true")."""
    from api.common.public_flags import flag_enabled

    return flag_enabled(self.SELF_HOSTED)

  def storage_configured(self) -> bool:
    return all((self.STORAGE_ENDPOINT_URL, self.STORAGE_BUCKET, self.STORAGE_ACCESS_KEY_ID, self.STORAGE_SECRET_ACCESS_KEY))

  def generate_frontend_url(self, path: str) -> str:
    return f"{self.FRONTEND_BASE_URL}/{path}"

  @model_validator(mode="after")
  def validate_production_settings(self) -> "Settings":
    """Validate that required settings are configured in production."""
    # Auth0 signs with its RSA key. An HMAC algorithm here would let a token signed with the public key (which anyone
    # can fetch) pass: python-jose has no fix for that (CVE-2026-85394), so only RSA algorithms are accepted.
    if not self.AUTH0_ALGORITHMS or any(not alg.startswith(("RS", "PS")) for alg in self.AUTH0_ALGORITHMS):
      raise ValueError(f"AUTH0_ALGORITHMS must list only RSA algorithms, got {self.AUTH0_ALGORITHMS}")

    # Dev auth trusts whatever email a bearer token names, so it must never run where real users can reach it.
    if self.AUTH_MODE == AuthMode.dev and self.ENV not in (Environment.development, Environment.testing):
      raise ValueError(f"AUTH_MODE=dev is only allowed in development and testing, not {self.ENV}")

    if self.ENV == Environment.production:
      missing = []

      # Required database settings
      if not self.POSTGRES_USER:
        missing.append("POSTGRES_USER")
      if not self.POSTGRES_PASSWORD:
        missing.append("POSTGRES_PASSWORD")

      # Auth is mandatory in production — an empty domain/audience would make
      # every authenticated request fail at runtime instead of failing the boot.
      if not self.AUTH0_DOMAIN:
        missing.append("AUTH0_DOMAIN")
      if not self.AUTH0_AUDIENCE:
        missing.append("AUTH0_AUDIENCE")
      # The MFA step-up asks Auth0 for the user's factors and fails closed: without the Management API every AAL1
      # session would be refused at runtime.
      if not self.AUTH0_MGMT_CLIENT_ID:
        missing.append("AUTH0_MGMT_CLIENT_ID")
      if not self.AUTH0_MGMT_CLIENT_SECRET:
        missing.append("AUTH0_MGMT_CLIENT_SECRET")

      if missing:
        raise ValueError(f"Missing required environment variables for production: {', '.join(missing)}")

    return self


settings = Settings()
