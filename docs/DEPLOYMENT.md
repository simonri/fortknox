# Deployment and operator notes

How Fortknox runs in production, what replaced Accounted's self-hosting kit, and the operator knowledge carried from Accounted's `docs/SELF-HOSTING.md` and `docs/DOCKER.md` that still applies. Local development is in [README.md](../README.md) and [CLAUDE.md](../CLAUDE.md); what the user switches on is PLAN §9 ([docs/port/PLAN.md](port/PLAN.md#9-switch-on-checklist-the-users-part)).

## How Fortknox runs

Fortknox follows Bessel's VPS pattern (PLAN §1, Hosting): one Docker Compose project behind the shared Traefik proxy, images on GHCR.

| Piece | Where |
|---|---|
| Services (`fortknox-postgres` with pgvector, `fortknox-redis`, `api`, `worker`, `web`) | [`docker-compose.prod.yml`](../docker-compose.prod.yml) |
| Images `ghcr.io/simonri/fortknox-api` and `-web`, tagged with the full commit SHA, `latest` moved after a healthy deploy | [`services/api/Dockerfile`](../services/api/Dockerfile), [`apps/web/Dockerfile`](../apps/web/Dockerfile), `.github/workflows/deploy.yml` |
| Deploy: pull, `python db.py upgrade` (Alembic) when the API changed, `up -d --wait`, then a health verification | `.github/workflows/deploy.yml` (dispatch-only until switch-on) |
| HTTPS: Traefik routers with the `letsencrypt-http` resolver; `app.<domain>` serves the web app and `/v1`, `api.<domain>` the API and `/mcp` | labels in `docker-compose.prod.yml` |
| Scheduled jobs: Dramatiq actors registered on the worker's APScheduler (`api.worker.scheduler`), one per Accounted cron route (`docs/port/manifest/crons.csv`) | `services/api/src/api/worker/` |
| Secrets: Infisical through `run.sh`, or the VPS `.env` | [`services/api/.env.example`](../services/api/.env.example), [`apps/web/.env.example`](../apps/web/.env.example), [`run.sh`](../run.sh) |
| Per-company integrations (Accounted's build-time extension presets) | `extension_data` enable flags (PLAN §4.8) |
| Health | `GET /healthz` on the API |

Two habits carry over from Accounted's guide:

- Keep the VPS `.env` readable only by the deploy user (`chmod 600 .env`): it holds the database password, the credential encryption key and vendor secrets.
- To roll back or hold a version, deploy a specific commit's images (`TAG=<sha>`); `latest` only moves after a deploy passed its health check.

Accounted's kit also hardened its containers. Only the non-root user is carried (`USER appuser` in `services/api/Dockerfile`, `USER node` in `apps/web/Dockerfile`). The rest is not in Fortknox yet and is deferred to the tooling module, which carries `docker-compose.prod.yml` and `deploy.yml` (PLAN §3.2) and takes the Dockerfile changes with them (`docs/port/FOLLOWUPS.md`, tooling):

- **Base images pinned by digest.** Accounted pinned `node:22-alpine@sha256:...` and `alpine:3.24@sha256:...` in source and bumped the digests by hand when upstream shipped security updates. Fortknox's `FROM python:3.12-slim-bookworm` and `FROM node:26-slim` float.
- **Least-privilege containers.** Accounted ran the app and the cron sidecar with `cap_drop: [ALL]`, `read_only: true` (writable `tmpfs` and volumes only where needed) and `security_opt: [no-new-privileges:true]`. `docker-compose.prod.yml` sets none of these on `api`, `worker` or `web`.
- **No public host port.** Accounted bound the app to `127.0.0.1` so only the reverse proxy reached it. Fortknox's `api` and `web` publish no host ports and are reached only through Traefik on the shared network, which keeps the same property.
- **Pin a deployed image by digest.** Accounted advised pinning `IMAGE_TAG` to a commit SHA or, for full integrity, to `<sha>@sha256:<digest>`. Fortknox's `TAG=<sha>` (above) covers the commit pin; a digest pin is part of the same follow-up.

## What replaced Accounted's self-hosting kit

Accounted shipped a single Next.js image run against a Supabase project, with a supercronic sidecar calling cron routes over HTTP and an optional Caddy overlay. None of that applies to Fortknox:

| Accounted | Fortknox |
|---|---|
| `docker/Dockerfile`, `docker/docker-entrypoint.sh` (`NEXT_PUBLIC_*` placeholders substituted into the bundle at start, read-only root, `next_runtime` volume) | `services/api/Dockerfile` and `apps/web/Dockerfile`; the web bundle reads its public settings at build time (`apps/web/vite.config.ts` `PUBLIC_ENV`). Non-root user carried; digest-pinned base, read-only root and `cap_drop: ALL` not yet (see above) |
| `docker/cron.Dockerfile`, `docker/crontab.self-hosted` (generated from `vercel.json`, `Authorization: Bearer $CRON_SECRET`; digest-pinned Alpine, checksum-verified supercronic, `nobody` user) | the worker's scheduler; crons are in-process actors, so there is no `CRON_SECRET`, no cron HTTP surface and no sidecar image. The worker runs from the API image, so it inherits that image's hardening and its gaps |
| `docker/compose.caddy.yml`, `docker/Caddyfile` | Traefik on the VPS |
| `docker/compose.build.yml`, `docker/compose.resources.yml` (Synology/Container Manager compatibility, CPU cap) | images built in CI by `deploy.yml`; one compose file, no overlays |
| `docker/.env.example`, `docker/setup.sh` (Supabase prompts) | the two `.env.example` files and Infisical |
| `docker/extensions.self-hosted.json` (build-time preset) | per-company `extension_data` flags |
| Supabase project, `supabase/bootstrap.sql`, `supabase db push`, Supabase Auth redirect URLs, storage bucket migration | Postgres in the compose project with Alembic migrations, Auth0 (PLAN §4.4), S3 (MinIO in dev) |
| `pg_cron` jobs: marking overdue supplier invoices (`20260303145744_supplier_invoice_overdue_cron`) and redacting expired invoice-delivery personal data (`20260722150000_harden_invoice_delivery_history`) | worker actors: `update_overdue_supplier_invoices` (daily 06:00 UTC, purchasing) and `invoices.redact_expired_delivery_pii` (daily 03:15 UTC, invoicing) |
| Resend or SMTP, Bedrock/Anthropic/OpenAI-compatible AI | SMTP only and OpenRouter (PLAN §1, Vendors) |

## Accounted behavior the modules preserve

These came from the self-hosting guide but describe product behavior, so the owning module ports them (PLAN §1 decision 1):

- **Invitations work without mail.** The invite is created and the accept link is returned to the inviter in the app (a copy button under the pending list), with a warn log `email service not configured: invite email skipped`; the token is never logged. Share the link manually; it is valid for 24 hours. Company invites have no re-send: revoke and invite again. (tenancy)
- **AI is optional.** Without credentials uploads are stored but not interpreted, the upload UI knows at once, and the assistant answers `503 ai_unconfigured`. The MCP server needs no AI backend. (platform `ai`, agent, documents)
- **Session timeouts are per-user opt-in** (`user_preferences.auto_logout`, default off). Hosted defaults for opted-in users: 30 minutes idle, 12 hours absolute, a warning 2 minutes before expiry; `0` disables a limit, and a force-all flag applies them to every user. (auth)
- **Without mail, invoices are still generated as PDFs** but cannot be emailed. (invoicing, channels)
- **SMTP requires TLS by default.** Implicit TLS on 465 (`SMTP_SECURE=true`) or STARTTLS on 587; a relay that cannot STARTTLS fails the send instead of sending credentials and invoice PDFs in cleartext. The two escapes are for a trusted LAN only: `SMTP_REQUIRE_TLS=false` (plaintext relay) and `SMTP_TLS_REJECT_UNAUTHORIZED=false` (self-signed certificate). (platform `mailer`, the one SMTP path core and channels both send through, ported from channels.api.01's source `src/extensions/general/email/lib/smtp-service.ts`; today's `SMTP_USE_TLS` setting defaults to off and has no STARTTLS-required mode, see `docs/port/FOLLOWUPS.md`)
- **The From header** is the company or brand name as display name with the platform sender address (`SMTP_FROM_EMAIL`), unless the company has a verified sending domain, in which case its own domain is used. (platform.api.03 `src/lib/email/service.ts`, channels.api.01 `sending-domains.ts`)
- **Invites when public signup is off.** With `AUTH_SIGNUPS_DISABLED=true` the invite route provisions the invitee's account through the auth provider's admin API before writing the invitation, and the in-app accept link is still returned to the inviter. In Accounted that was the GoTrue admin API, which mailed its own set-password link; under Auth0 (PLAN §4.4) the tenancy port decides the Management API equivalent. (tenancy.api.01, `src/app/api/company/members/invite/route.ts`; auth)
- **`PERSONNUMMER_ENCRYPTION_KEY` is required.** It encrypts every stored personnummer (employees, customers, ROT/RUT invoices); without it the app refuses to store one, with `PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED` (503, "Lönemodulen är inte konfigurerad: krypteringsnyckeln för personnummer (PERSONNUMMER_ENCRYPTION_KEY) saknas i driftmiljön. Kontakta supporten."). Generate it once and never change it: personnummer encrypted with an earlier key cannot be read again. Accounted's `docker/setup.sh` generates it and never replaces an existing one; Fortknox keeps it in Infisical (escrow: below). (platform)
- **SIE import is on by default on a self-hosted install** (`SIE_IMPORT_JOBS` defaults to true when the install is self-hosted, false on hosted); `SIE_IMPORT_JOBS=false` stops admitting new imports while running ones finish, and the refusal names the setting. ([operations/sie-import-backbone.md](operations/sie-import-backbone.md), import_export)
- **`AI_CALL_TIMEOUT_SECONDS`** (default 120) is how long one structured answer or one document reading may take, retries included, before it is ended and counted as the provider not answering; scheduled jobs still end their model calls shortly before their own time is up. (agent, platform `ai`)
- **Provisioning customers from a backend.** An operator key (live, all companies, `companies:write`, `service_accounts:manage` plus every scope the customers' keys need) creates each customer's company (`POST /api/v1/companies`, one `Idempotency-Key` per customer), a service account (`POST .../service-accounts`, sponsored by the operator user unless `sponsor_user_id` is given) and its key (`POST .../service-accounts/{id}/keys`, the secret returned once, not idempotent). Rotation mints a second key before revoking the first (five live keys per account, 25 live accounts per company); offboarding revokes the account and every key, and the company and its books stay. A service-account key acts for its sponsor, answers `403 SERVICE_ACCOUNT_SUSPENDED` when the sponsor loses owner or admin or the company is archived, and can never create accounts or mint keys. (public_api.api.14)
- **The documents store is private and WORM.** Accounted's migration 024 created the `documents` bucket private, with a 50 MB per-file limit and no update or delete of any stored object. The documents and storage ports keep that on S3: no public access, the 50 MB limit, no overwrite and no delete. This is stricter than CLAUDE.md Hard Rule 5, which covers documents linked to posted entries. (documents; platform `storage`)
- **Crons for a disabled integration are scheduled anyway** and answer a cheap no-op for companies without the integration, so enabling it later needs no schedule change. (each owning module's actor; integrations_core enable check)
- **The health check queries the database**, so it is unhealthy until migrations are applied, and reports `version` as the build commit SHA prefix when one was set at build time, otherwise `1.0.0`. (platform.api.01, the port of `GET /api/health` in `src/app/api/health/route.ts`; the API's current probe is `GET /healthz`)

Dropped with the self-hosting kit, because Fortknox has one provider for each: the AI backend precedence (Bedrock, then Anthropic, then OpenAI-compatible), the `AI_PROVIDER`/`BEDROCK_*` overrides and the static-AWS-key requirement for extraction (Fortknox uses OpenRouter only, PLAN §1; which agent flows need an Anthropic-family model is the agent module's call), the Resend provider selection and delivery webhook (SMTP only), the "no admin account, anyone can sign up" first-login flow (Auth0 signup settings, auth module), and "there is no Sentry integration" (Fortknox keeps Sentry, PLAN §1 Vendors). Push notifications (VAPID keys) are gone from Accounted itself at f55bc8614, with its push-notifications extension.

## Backups and the seven-year archive

Accounted's sovereign self-host guide (`docs/SOVEREIGN.md`) and its `scripts/self-host/backup.sh` / `restore.sh` set the bar for keeping the books: the ledger and its underlag must be kept for seven years after the end of the fiscal year (BFL 7 kap.), and a self-run database has no managed backups. Fortknox has no backup job yet (`docs/port/FOLLOWUPS.md`, tooling). What Accounted's kit did, and what a Fortknox backup has to do:

- **A nightly set**: a logical `pg_dump` (custom format) of the database plus the documents in S3 with each object's content type (Accounted's storage tar kept it as storage-api's `user.supabase.*` extended attributes, so its scripts need GNU tar), with a SHA-256 manifest, uploaded to a separate S3-compatible bucket and kept immutable for 35 days.
- **A yearly archive copy after bokslut**, kept seven years plus margin (Accounted used 2,700 days) under S3 Object Lock in COMPLIANCE mode, so nobody, the operator included, can delete it before the retention date. Object Lock can only be enabled when the bucket is created.
- **A consistent yearly set**: the database dump and the documents copy are taken one after the other, so the yearly run stops the `api` and `worker` services for the window. The nightly run accepts the gap; the next night covers it.
- **Loud failure**: alert on a non-zero exit.
- **The encryption keys, escrowed with the set**: a database dump alone does not restore the books. Accounted's set optionally carried the `db-config` volume with the pgsodium root key, and its restore drill restored that key first, because without it the Vault-encrypted columns are unreadable after a restore. Fortknox encrypts at the application layer instead, so the keys live in the environment, not the database. The rule: **every application-layer encryption key that protects stored data is escrowed**, not only the ones for credentials a user could re-enter. The schema, ported 1:1 from Accounted, holds data under these keys (Accounted's names until each owning module ports its setting):
  - `PERSONNUMMER_ENCRYPTION_KEY`, first: employee personnummer (`employees.personnummer`, salary), the ROT/RUT buyer personnummer on invoices (`deduction_personnummer_encrypted`, invoicing) and the provider-migration snapshots. Losing it leaves personnummer in the archived books unreadable after a restore, which is permanent data loss.
  - `BANKID_ENCRYPTION_KEY`: the personnummer stored for BankID identities and annual-report signers (`signer_personnummer_encrypted`, closing).
  - `FORTKNOX_CREDENTIALS_ENCRYPTION_KEY` (the Fernet key for third-party credentials), `SHOPIFY_CREDENTIALS_ENCRYPTION_KEY`, `WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY` and `ZETTLE_CREDENTIALS_ENCRYPTION_KEY` (webshop credentials and tokens).
  - `SKATTEVERKET_TOKEN_ENCRYPTION_KEY` (the BankID tokens), `MAIL_TOKEN_ENCRYPTION_KEY` (mail OAuth tokens) and `WHATSAPP_PHONE_ENCRYPTION_KEY` (stored phone numbers).
  - The cloud-backup refresh-token key: the long-lived cloud-backup OAuth refresh tokens in `extension_data` (`connection.refresh_token_encrypted`, AES-256-GCM). Accounted had no setting of its own for it and derived the key as `sha256('cloud-backup:v1:' + SUPABASE_SERVICE_ROLE_KEY)`; Fortknox has no service-role key, so the import_export port names a dedicated setting, and that setting is escrowed here.

  A key a later port adds for stored data joins this list. Keep a copy of each key, from every key generation a retained set was written under, escrowed beside the backup set (a secret store or sealed copy outside the instance, not in the same bucket as the dumps) for as long as the sets they decrypt are kept. A restored database without them comes back with personnummer, credentials and tokens that cannot be decrypted; tokens a user can re-issue are the least of it.
- **A restore drill before it is needed**: restore a set into a scratch stack started with the escrowed production keys (not freshly generated ones), verify the checksums, confirm a stored personnummer and a stored credential decrypt, open a verifikat and its underlag, run the document-archive verification once (Accounted's `/api/documents/verify/cron`, a documents-module actor in Fortknox; it recomputes SHA-256 over the archive and reports mismatches), and write down how long it took. That number is the recovery time.

Accounted's ACL manifest check (`scripts/self-host/acl-manifest.sql`, restore stops on any grant difference) guarded Supabase's `anon`/`authenticated` grants through `pg_dump`; Fortknox has no such roles (PLAN §4.1), so it has no counterpart. The rest of `docs/SOVEREIGN.md` is not carried: the Supabase self-hosting gotchas, the Swedish provider comparison (Elastx, GleSYS, Safespring), Swedish AI inference endpoints (Fortknox uses OpenRouter, PLAN §1), Coolify, and the dependency list of Accounted's stack.

## Vendor credentials

Facts about registering Fortknox's own vendor credentials, carried from Accounted. Variable names are Accounted's; the banking, skatteverket and mcp modules set the `FORTKNOX_*` names when they port the settings.

### Enable Banking (bank sync)

Create an application in the Enable Banking control panel. Production access in restricted mode covers your own company's accounts and needs no AISP licence. It does **not** cover other parties' accounts: an instance hosting client companies (a byrå, a consultant team) is connecting accounts it does not own, which is licensed account-information service under PSD2 and lag (2010:751) om betaltjänster. Such an instance needs an AISP registration (its own, or a connector key, below).

Register the redirect URL `<app URL>/api/extensions/enable-banking/callback` (Accounted's path; the banking module ports the route) and set:

```bash
ENABLE_BANKING_APP_ID=...                              # application id from the control panel
ENABLE_BANKING_PRIVATE_KEY=...                         # the private key as base64-encoded PEM (a bare base64 DER body also works; a raw PEM does not)
# ENABLE_BANKING_API_URL=https://api.enablebanking.com # default; https://api.tilisy.com is the sandbox
# ENABLE_BANKING_PSU_TYPE=business                     # default; enskild firma companies are sent as personal automatically
```

The `_PRODUCTION` variants (`ENABLE_BANKING_APP_ID_PRODUCTION`, `ENABLE_BANKING_PRIVATE_KEY_PRODUCTION`, `ENABLE_BANKING_API_URL_PRODUCTION`) win over the plain names when both are set. Always set the id and the key as a pair: either one alone switches the bank upstream out of connector mode and leaves neither the connector nor a working own client.

### Skatteverket (VAT and AGI submission, skattekonto sync)

Apply for API access in Skatteverket's developer portal (Utvecklarportalen): a separate OAuth2 client and API gateway credentials, one integration agreement per API (momsdeklaration, the two arbetsgivardeklaration APIs, skattekonto), and Skatteverket's approval test before production access.

Request the scopes the app sends on every authorization: `momsdeklaration inkforetag skahmst skattekonto ska agd agdredovisningperiod`. Both AGI scopes are required: `agd` for inlämning and `agdredovisningperiod` for kvittenser; a token missing the second one files fine and then fails on the receipt.

Register the redirect URI `<web app URL>/extensions/ext/skatteverket/callback` (the web app's page, not the API's route) and set the variables below. When the registered host is not the app's own, set `FORTKNOX_SKV_OAUTH_BASE_URL` to it, the same value for the API and the web build.

```bash
FORTKNOX_SKATTEVERKET_ENABLED=true
FORTKNOX_SKATTEVERKET_OAUTH2_CLIENT_ID=...
FORTKNOX_SKATTEVERKET_OAUTH2_CLIENT_SECRET=...
FORTKNOX_SKATTEVERKET_APIGW_CLIENT_ID=...
FORTKNOX_SKATTEVERKET_APIGW_CLIENT_SECRET=...
FORTKNOX_SKATTEVERKET_TOKEN_ENCRYPTION_KEY=...                  # openssl rand -base64 32; encrypts the BankID tokens at rest
FORTKNOX_SKATTEVERKET_ENV=production                            # drives payload limits; defaults to test
FORTKNOX_SKATTEVERKET_OAUTH_BASE_URL=https://peroauth2.skatteverket.se/oauth2/v1/per
FORTKNOX_SKATTEVERKET_API_BASE_URL=https://api.skatteverket.se/momsdeklaration/v1
FORTKNOX_SKATTEVERKET_AGD_INLAMNING_API_BASE_URL=https://api.skatteverket.se/arbetsgivardeklaration/inlamning/v1
FORTKNOX_SKATTEVERKET_AGD_PERIOD_API_BASE_URL=https://api.skatteverket.se/arbetsgivardeklaration/hanteraredovisningsperiod/v1
FORTKNOX_SKATTEVERKET_SKATTEKONTO_API_BASE_URL=https://api.skatteverket.se/beskattning/skattekonto/v2
```

- **Set all five base URLs.** Every default points at Skatteverket's test environment, which only accepts a test BankID, so a production client with a missing URL fails at login.
- **Kill switch.** `FORTKNOX_SKATTEVERKET_DISABLED=true` makes every Skatteverket API call fail closed until removed (the BankID login itself is not blocked, only what follows it).
- **The token encryption key cannot be rotated.** There is no dual-key rotation: changing it makes every stored token undecryptable, and every user reconnects with BankID.
- The `FORTKNOX_SKATTEVERKET_SYSTEM_*` variables and `FORTKNOX_SKATTEVERKET_OMBUD_ORG_NUMBER` belong to the hosted ombud certificate (PLAN §9). `uv run python -m api.cli skatteverket cert-to-env <file.p12> infisical` turns the .p12 into its two values, and `... skatteverket smoke-ombud --env <file>` makes the first live calls on it.
- Setting either `FORTKNOX_SKATTEVERKET_OAUTH2_CLIENT_ID` or `FORTKNOX_SKATTEVERKET_APIGW_CLIENT_ID` switches the Skatteverket upstream out of connector mode.

### Connector subscription (instance side)

Accounted gated six capabilities on a self-hosted instance behind services only the hosted product operates: bank sync (its PSD2/AISP credentials), Skatteverket API submission and skattekonto sync (its registered client), Peppol (its contracted access point), company lookup (TIC), provider migration (the migration gateway) and reminders, debt collection and invoice delivery (a provider reached only through the connector service). A **connector key** (`GNUBOK_CONNECTOR_KEY=gnubok_ck_...`, optional `GNUBOK_CONNECT_URL`, default `https://connect.accounted.se`; keys come from Accounted's application form) unlocks them for every company on the instance. The mcp module ports both sides (`/api/connector/status`, `/api/connector/sync`, `/api/connector/sync/cron`, `src/lib/connect`); the wire names stay (PLAN §1 decision 2). The behavior to preserve:

- The hourly sync reports the instance's active company count; the hosted service answers with the key's status and scopes, and the instance writes `capability_grants` rows with `source = 'connector'` that expire after **72 hours** (or three days past the paid period, whichever is sooner). Those rows are the offline cache: a shorter hosted outage changes nothing, a revoked or lapsed key freezes the connector capabilities within days, and nothing phones home for permission to run the bookkeeping. Without a key the sync answers `not_configured`.
- In connector mode (key set, no own credentials for that upstream) bank sync and Skatteverket carry traffic through the hosted proxy, while all tokens (the bank session id, the BankID tokens) stay encrypted in the instance's own database. Skatteverket still needs `SKATTEVERKET_ENABLED=true` and `SKATTEVERKET_TOKEN_ENCRYPTION_KEY` on the instance.
- Bank paging, the booked-only filter and normalization run on the hosted service (`POST /api/connect/bank/sync`); the instance sends its session id, receives the rows plus the raw provider pages it archives, and keeps computing its own stored transaction keys, so dedup does not change.
- `CONNECT_BANK_CANARY_COMPANIES` and `CONNECT_SKV_CANARY_COMPANIES` (comma-separated company ids) route only those companies through the connector while own credentials stay set. For Skatteverket the listed companies' user-token data calls (skattekonto, moms, AGI) go through the connector's data proxy, while the instance's own OAuth client still refreshes the tokens. (mcp.api.06 `src/lib/connect/instance/upstreams.ts`, skatteverket.api.03 `api-client.ts`)
- Peppol through the connector: leave every `QVALIA_*` variable and `PEPPOL_TRANSPORT_PROVIDER` unset with a key carrying the `peppol` scope. The hosted side enforces one receiving registration per company, a shared registration cap and ownership; a participant identifier the key does not allow is refused with `CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED`. Delivery status arrives by polling, not by webhook. Setting `QVALIA_API_KEY` or `QVALIA_PARTNER_REG_NO` switches Peppol to an own access-point account ([PEPPOL_FOUNDATION.md](PEPPOL_FOUNDATION.md)).
- `GNUBOK_CONNECT_URL` must be https (plain http only for loopback); an invalid URL disables the connector with a warning.
- The key is tied to the instance's address on its first sync, so the public https app URL must be set before the key is added. A sync from `http://` or `localhost` does not tie it, and bank and Skatteverket connections, which return to that address after BankID, wait until it is set.
- Bank payments (Betala via banken: paying supplier invoices from the company's bank account with BankID) run only through the connector, hosted and self-hosted alike; there is no own-credentials form. The key needs the `payments` scope, and every company the key entitles to bank sync sees the feature; `OPENPAYMENTS_COMPANY_IDS` narrows it to a pilot (comma-separated company ids) or opens it to everyone (`*`). Each paying company completes the provider's company verification once (a BankID-signed form from Inställningar, Betalningar). A self-hosted key's `payments` scope carries a monthly payment cap and the companies it may pay as, enforced by the connector service; the instance's own monthly allowance applies on top. Bankgiro lookups are not offered through a self-hosted key.
- Reminders, debt collection and invoice delivery run through a provider a company activates itself, reached only through the connector service. Two optional scopes carry it, `collections` (reminders, collection cases, the provider's payouts) and `delivery` (post, digital mailbox or e-invoice); they are not issued to self-hosted keys yet, so the feature stays hidden on a self-host. `COLLECTIONS_ENABLED` and `COLLECTIONS_PILOT_COMPANIES` only ever stop new work: duties toward a case already handed over keep running.
- An instance with its own credentials for an upstream provides that service itself and is never connector-gated for it.
