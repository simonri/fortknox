"""Process initialization (port of lib/init.ts, what is left of it in Fortknox).

Accounted's `ensureInitialized()` (at f55bc8614, loaded once per process from instrumentation.ts) does these things.
In Fortknox:

- validate the environment, first, so a failed init leaves nothing behind: `api.settings` (pydantic settings,
  validated at import; the Supabase and CRON_SECRET variables have no counterpart). The log-only warning about
  missing extension variables is kept here (`missing_extension_environment`), with Fortknox's names for them;
- wire the extension context factory and load extensions: gone, former extensions are modules (PLAN 4.8);
- `ensureObservability()`, the PostHog sink when analytics is enabled, once per process: here
  (api.common.analytics.ensure_observability);
- subscribe the core event consumers (lib/composition/event-consumers.ts) once per process: each module's
  `handlers.py`, imported by `api.events.registry` at import time (PLAN 4.5). A Python module is imported once per
  process, so the per-process guards Accounted keeps on globalThis (lib/global-singleton.ts) are this module's own
  state;
- `installEventOutbox()` (events.api.03): wired in here by that chunk. Until then the outcome is head's with
  EVENT_OUTBOX_MODE off, its default: the bus never calls the outbox writer;
- `registerConnectPaymentsProvider()`: here (api.transactions.payments.initiation_connect). Without a Connect key it
  registers nothing and every payments door answers unavailable;
- register the configured Peppol transports: here (api.invoices.transports, Qvalia and the connector);
- register the outbound email service (SMTP, api.mailer.smtp) when it is configured: here.

`ensure_initialized()` is called once by the API app and by the worker at startup. Idempotent.
"""

import os

from api.common.analytics.ensure_observability import ensure_observability
from api.common.logger import create_logger
from api.mailer.smtp import configure_email_service
from api.settings import settings

log = create_logger("init")

_initialized = False

REQUIRED_EXTENSION_VARS: tuple[tuple[str, ...], ...] = (
  # Each entry is one logical requirement, met when ANY of its names is set (the _PRODUCTION variants first, as
  # Enable Banking's JWT signer reads them).
  ("FORTKNOX_ENABLE_BANKING_APP_ID_PRODUCTION", "FORTKNOX_ENABLE_BANKING_APP_ID"),
  ("FORTKNOX_ENABLE_BANKING_PRIVATE_KEY_PRODUCTION", "FORTKNOX_ENABLE_BANKING_PRIVATE_KEY"),
  # AI features: Accounted's AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (Bedrock); the OpenRouter key here (DECISIONS
  # 2026-11-15, AI backends).
  ("FORTKNOX_OPENROUTER_API_KEY",),
  # WhatsApp inbox (Meta Cloud API, phone PII at rest).
  ("FORTKNOX_WHATSAPP_ACCESS_TOKEN",),
  ("FORTKNOX_WHATSAPP_PHONE_NUMBER_ID",),
  ("FORTKNOX_WHATSAPP_APP_SECRET",),
  ("FORTKNOX_WHATSAPP_VERIFY_TOKEN",),
  ("FORTKNOX_WHATSAPP_PHONE_HASH_KEY",),
  ("FORTKNOX_WHATSAPP_PHONE_ENCRYPTION_KEY",),
)


def _is_set(name: str) -> bool:
  """Set in the process environment, or in the settings (a declared field, or an extra the env file carried)."""
  field = name.removeprefix("FORTKNOX_")
  extra = settings.model_extra or {}
  return bool(os.environ.get(name) or getattr(settings, field, None) or extra.get(field.lower()) or extra.get(name.lower()))


def missing_extension_environment() -> list[str]:
  """The requirements of REQUIRED_EXTENSION_VARS none of whose names is set, each as "A or B"."""
  return [" or ".join(aliases) for aliases in REQUIRED_EXTENSION_VARS if not any(_is_set(name) for name in aliases)]


def ensure_initialized() -> None:
  global _initialized
  if _initialized:
    return
  missing = missing_extension_environment()
  if missing:
    log.warn(f"Missing extension environment variables (extensions needing them may not work): {', '.join(missing)}")
  # ensureObservability(): PostHog Error Tracking, gated on the token, so with none (core, CI, self-hosted) the sink
  # stays the no-op and PostHog is never constructed and never contacted.
  ensure_observability()
  # Outbound mail over SMTP when it is configured (PLAN 4.6; Accounted's createEmailService for EMAIL_PROVIDER=smtp).
  configure_email_service()
  # The Peppol Access Point adapters the environment configures (lib/init.ts registerConfiguredPeppolTransports).
  # Imported here: the transports reach the invoicing package, which imports far more than init needs at import time.
  from api.invoices.transports import register_configured_peppol_transports

  register_configured_peppol_transports()
  # Bank payments through Connect, when this installation has a connector key.
  from api.transactions.payments.initiation_connect import register_connect_payments_provider

  register_connect_payments_provider()
  # The core event-bus subscriptions (event log, document read, webhooks), made by importing the registry.
  import api.events.registry  # noqa: F401

  _initialized = True
