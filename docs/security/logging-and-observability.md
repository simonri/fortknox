<!-- Carried from Accounted's docs/security/logging-and-observability.md (dev_knowledge.knowledge.03). -->

> **Carried from Accounted.** The redaction contract is Accounted's, kept as written, and binds every Fortknox emission path (logs, Sentry, PostHog, any future vendor). "The pipeline in Fortknox" replaces Accounted's description of its own pipeline, kept below it as history. Accounted's names map to the platform port: `captureException`/`captureMessage` and `registerObservabilitySink()` to its Python equivalents, `redact()`/`redactString()` to the ported redact module, `NEXT_PUBLIC_OBSERVABILITY_DSN` to a public web build-time variable, the tests under `src/lib/observability/__tests__/` to pytest.

# Logging and Observability Pipeline

This document states what the logging pipeline actually is in production, and
the non-negotiable redaction contract for anything that forwards log data to a
third party.

## The pipeline in Fortknox

- `api.logging` writes structured records (structlog) to stdout/stderr, collected by Docker on the VPS. Accounted's Vercel log drain has no counterpart.
- `api.sentry` registers the Sentry SDK at API startup when `FORTKNOX_ENV=production` and `FORTKNOX_SENTRY_DSN` are both set (Fortknox keeps Sentry, PLAN §1 Vendors). It sends no request bodies and no local variables, and scrubs events by key with Sentry's default denylist plus Fortknox's credential field names (`CREDENTIAL_FIELDS`).
- Accounted's provider-agnostic seam (`src/lib/logger.ts`, `src/lib/observability/sink.ts`, `redact.ts`) is the platform module's (platform.api.06), not ported yet.

So the redaction contract below is a requirement on the platform port, not a description of today's code: the Sentry scrubber matches keys only, and does not yet apply the personnummer, email, Swedish IBAN or API-key patterns to every string (`docs/port/FOLLOWUPS.md`, platform).

<details>
<summary>Accounted's pipeline, as written</summary>

### The pipeline today

- `src/lib/logger.ts` writes structured log records to stdout/stderr. On hosted
  (Vercel) these are collected by the platform and delivered through the
  configured Vercel log drain, which is the production log delivery path.
- `src/lib/observability/sink.ts` is a provider-agnostic seam for an error
  tracking vendor. It is a deliberate no-op until an adapter is registered
  with `registerObservabilitySink()` from a server-side init path. No adapter
  is registered by default, so self-hosted builds carry no third-party
  runtime dependency and setting the DSN environment variables alone changes
  nothing.

That means: until a vendor adapter is wired, error-level events reach a human
only through the log drain. Any production deployment that wants alerting
must either configure the log drain with alert rules or register a sink
adapter; a no-op sink is not an alerting pipeline on its own.

</details>

## Redaction contract (GDPR, non-negotiable)

`src/lib/observability/redact.ts` is the single source of truth for what must
never leave the process in clear text: a key denylist (passwords, tokens,
IBAN, personnummer, ...), a personnummer regex applied to every string, and
substring patterns for emails, Swedish IBANs, and API keys (the `gnubok_` prefixes).

Structural guarantees, verified in the code:

- Every public entry point of the sink module (`captureException`,
  `captureMessage`) runs `redact()` / `redactString()` on the error, the
  message, and the context BEFORE the registered adapter sees anything. There
  is no code path from application data to a vendor that skips redaction.
- Adapters receive errors already serialized and redacted as plain objects,
  never live `Error` instances, and must not re-fetch original values.
- `redact()` is idempotent, so double-redaction on records the logger already
  cleaned is safe and is intentionally not "optimised away".
- In the browser, PostHog's `before_send` (`redactExceptionEvent` in
  `src/lib/analytics/client.ts`) runs `redact()` over the error payload of
  every exception event (`$exception_list`, `$exception_steps`,
  `$exception_message`), whichever path raised it: the SDK's capture of uncaught errors and
  rejections, the errors held before PostHog starts, and the errors an error
  boundary caught. An exception that cannot be redacted is dropped, not sent.
  (In Fortknox, platform.api.09's port of `client.ts` into
  `apps/web/src/lib/analytics/` must install the same `before_send`; not
  ported yet.)

Rules for anyone adding an adapter or a new emission path:

1. Never call a vendor SDK directly from application code. Route through
   `captureException` / `captureMessage` so redaction stays structural.
2. A browser-side adapter (one reading `NEXT_PUBLIC_OBSERVABILITY_DSN`) ships
   data straight from the user's browser to the vendor and bypasses every
   server-side control. It MUST apply the same redaction module before
   emitting: import from `src/lib/observability/redact.ts` and run all payloads
   through `redact()` / `redactString()` client-side. Do not register a
   browser adapter that forwards raw console or log payloads.
3. Do not add a log emission path (new logger, direct `console.*` forwarding,
   CI log shipping) that reaches a third party without going through the
   redact module first.

The redaction behavior is pinned by unit tests under
`src/lib/observability/__tests__/`; extend them when the denylist or patterns
change.
