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

## What replaced Accounted's self-hosting kit

Accounted shipped a single Next.js image run against a Supabase project, with a supercronic sidecar calling cron routes over HTTP and an optional Caddy overlay. None of that applies to Fortknox:

| Accounted | Fortknox |
|---|---|
| `docker/Dockerfile`, `docker/docker-entrypoint.sh` (`NEXT_PUBLIC_*` placeholders substituted into the bundle at start, read-only root, `next_runtime` volume) | `services/api/Dockerfile` and `apps/web/Dockerfile`; the web bundle reads its public settings at build time (`apps/web/vite.config.ts` `PUBLIC_ENV`) |
| `docker/cron.Dockerfile`, `docker/crontab.self-hosted` (generated from `vercel.json`, `Authorization: Bearer $CRON_SECRET`) | the worker's scheduler; crons are in-process actors, so there is no `CRON_SECRET` and no cron HTTP surface |
| `docker/compose.caddy.yml`, `docker/Caddyfile` | Traefik on the VPS |
| `docker/compose.build.yml`, `docker/compose.resources.yml` (Synology/Container Manager compatibility, CPU cap) | images built in CI by `deploy.yml`; one compose file, no overlays |
| `docker/.env.example`, `docker/setup.sh` (Supabase prompts) | the two `.env.example` files and Infisical |
| `docker/extensions.self-hosted.json` (build-time preset) | per-company `extension_data` flags |
| Supabase project, `supabase/bootstrap.sql`, `supabase db push`, Supabase Auth redirect URLs, storage bucket migration | Postgres in the compose project with Alembic migrations, Auth0 (PLAN §4.4), S3 (MinIO in dev) |
| `pg_cron` job marking overdue supplier invoices (migration 048) | a worker actor (`update_overdue_supplier_invoices`, daily 06:00 UTC) owned by the purchasing module |
| Resend or SMTP, Bedrock/Anthropic/OpenAI-compatible AI | SMTP only and OpenRouter (PLAN §1, Vendors) |

## Accounted behavior the modules preserve

These came from the self-hosting guide but describe product behavior, so the owning module ports them (PLAN §1 decision 1):

- **Invitations work without mail.** The invite is created and the accept link is returned to the inviter in the app (a copy button under the pending list), with a warn log `email service not configured: invite email skipped`; the token is never logged. Company invites have no re-send: revoke and invite again. (tenancy)
- **AI is optional.** Without credentials uploads are stored but not interpreted, the upload UI knows at once, and the assistant answers `503 ai_unconfigured`. The MCP server needs no AI backend. (platform `ai`, agent, documents)
- **Session timeouts are per-user opt-in** (`user_preferences.auto_logout`, default off). Hosted defaults for opted-in users: 30 minutes idle, 12 hours absolute, a warning 2 minutes before expiry; `0` disables a limit, and a force-all flag applies them to every user. (auth)
- **Without mail, invoices are still generated as PDFs** but cannot be emailed. (invoicing, channels)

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

Register the redirect URI `<app URL>/api/extensions/ext/skatteverket/callback` (Accounted's path) and set:

```bash
SKATTEVERKET_ENABLED=true
SKATTEVERKET_OAUTH2_CLIENT_ID=...
SKATTEVERKET_OAUTH2_CLIENT_SECRET=...
SKATTEVERKET_APIGW_CLIENT_ID=...
SKATTEVERKET_APIGW_CLIENT_SECRET=...
SKATTEVERKET_TOKEN_ENCRYPTION_KEY=...                  # openssl rand -base64 32; encrypts the BankID tokens at rest
SKATTEVERKET_ENV=production                            # drives payload limits; defaults to test
SKATTEVERKET_OAUTH_BASE_URL=https://peroauth2.skatteverket.se/oauth2/v1/per
SKATTEVERKET_API_BASE_URL=https://api.skatteverket.se/momsdeklaration/v1
SKATTEVERKET_AGD_INLAMNING_API_BASE_URL=https://api.skatteverket.se/arbetsgivardeklaration/inlamning/v1
SKATTEVERKET_AGD_PERIOD_API_BASE_URL=https://api.skatteverket.se/arbetsgivardeklaration/hanteraredovisningsperiod/v1
SKATTEVERKET_SKATTEKONTO_API_BASE_URL=https://api.skatteverket.se/beskattning/skattekonto/v2
```

- **Set all five base URLs.** Every default points at Skatteverket's test environment, which only accepts a test BankID, so a production client with a missing URL fails at login.
- **Kill switch.** `SKATTEVERKET_DISABLED=true` makes every Skatteverket API call fail closed until removed (the BankID login itself is not blocked, only what follows it).
- **The token encryption key cannot be rotated.** There is no dual-key rotation: changing it makes every stored token undecryptable, and every user reconnects with BankID.
- The `SKATTEVERKET_SYSTEM_*` variables and `SKATTEVERKET_OMBUD_ORG_NUMBER` belong to the hosted ombud certificate (PLAN §9; Accounted's `scripts/skv-cert-to-env.sh`, ported by the skatteverket module).
- Setting either `SKATTEVERKET_OAUTH2_CLIENT_ID` or `SKATTEVERKET_APIGW_CLIENT_ID` switches the Skatteverket upstream out of connector mode.

### Connector subscription (instance side)

Accounted gated five capabilities on a self-hosted instance behind services only the hosted product operates: bank sync (its PSD2/AISP credentials), Skatteverket API submission and skattekonto sync (its registered client), Peppol (its contracted access point), company lookup (TIC) and provider migration (the migration gateway). A **connector key** (`GNUBOK_CONNECTOR_KEY=gnubok_ck_...`, optional `GNUBOK_CONNECT_URL`) unlocks them for every company on the instance. The mcp module ports both sides (`/api/connector/status`, `/api/connector/sync`, `/api/connector/sync/cron`, `src/lib/connect`); the wire names stay (PLAN §1 decision 2). The behavior to preserve:

- The hourly sync reports the instance's active company count; the hosted service answers with the key's status and scopes, and the instance writes `capability_grants` rows with `source = 'connector'` that expire after **72 hours** (or three days past the paid period, whichever is sooner). Those rows are the offline cache: a shorter hosted outage changes nothing, a revoked or lapsed key freezes the connector capabilities within days, and nothing phones home for permission to run the bookkeeping. Without a key the sync answers `not_configured`.
- In connector mode (key set, no own credentials for that upstream) bank sync and Skatteverket carry traffic through the hosted proxy, while all tokens (the bank session id, the BankID tokens) stay encrypted in the instance's own database. Skatteverket still needs `SKATTEVERKET_ENABLED=true` and `SKATTEVERKET_TOKEN_ENCRYPTION_KEY` on the instance.
- Bank paging, the booked-only filter and normalization run on the hosted service (`POST /api/connect/bank/sync`); the instance sends its session id, receives the rows plus the raw provider pages it archives, and keeps computing its own stored transaction keys, so dedup does not change.
- `CONNECT_BANK_CANARY_COMPANIES` and `CONNECT_SKV_CANARY_COMPANIES` (comma-separated company ids) route only those companies through the connector while own credentials stay set.
- Peppol through the connector: leave every `QVALIA_*` variable and `PEPPOL_TRANSPORT_PROVIDER` unset with a key carrying the `peppol` scope. The hosted side enforces one receiving registration per company, a shared registration cap and ownership; a participant identifier the key does not allow is refused with `CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED`. Delivery status arrives by polling, not by webhook. Setting `QVALIA_API_KEY` or `QVALIA_PARTNER_REG_NO` switches Peppol to an own access-point account ([PEPPOL_FOUNDATION.md](PEPPOL_FOUNDATION.md)).
- `GNUBOK_CONNECT_URL` must be https (plain http only for loopback); an invalid URL disables the connector with a warning.
- An instance with its own credentials for an upstream provides that service itself and is never connector-gated for it.
