"""Capability keys (port of src/lib/entitlements/keys.ts, ported early by tenancy.api.01).

The single namespace behind the SaaS paywall and the per-tenant modularity. Each key names one gateable feature; a
company "has" it when an unexpired capability_grant exists (entitlement) and it isn't explicitly disabled
(enablement). These keys are a stable contract: grant rows and per-tenant toggles reference them. Add keys; never
rename one.
"""

from typing import Final, Literal

type CapabilityKey = Literal[
  "ai",
  "bank_sync",
  "skatteverket",
  "email_send",
  "org_lookup",
  "vat_validation",
  "currency_rates",
  "cloud_backup",
  "migration",
  "bolagsverket",
  "stripe_payments",
  "woocommerce_sync",
  "shopify_sync",
  "zettle_sync",
  "multi_user",
  "custom_sender_domain",
  "peppol",
  "collections",
  "signing",
]


class _Capability:
  """CAPABILITY.<key> reads as in the TS (`CAPABILITY.multi_user`)."""

  ai: Final = "ai"
  bank_sync: Final = "bank_sync"
  skatteverket: Final = "skatteverket"
  email_send: Final = "email_send"
  org_lookup: Final = "org_lookup"
  vat_validation: Final = "vat_validation"
  currency_rates: Final = "currency_rates"
  cloud_backup: Final = "cloud_backup"
  migration: Final = "migration"
  bolagsverket: Final = "bolagsverket"
  stripe_payments: Final = "stripe_payments"
  woocommerce_sync: Final = "woocommerce_sync"
  shopify_sync: Final = "shopify_sync"
  zettle_sync: Final = "zettle_sync"
  multi_user: Final = "multi_user"
  custom_sender_domain: Final = "custom_sender_domain"
  # Peppol e-invoicing. Never free: on hosted it needs a paid account plus the operator-granted Peppol access on top
  # of the plan; on a self-host it is brokered through the connector.
  peppol: Final = "peppol"
  # Reminders, debt collection and invoice delivery through a provider the company activates itself. The grant gates
  # START paths only (activation, handover, delivery, the daily batch): a lapsed plan or trial never stops the duties
  # toward a case already open at the provider.
  collections: Final = "collections"
  # BankID signing of archive documents and the board's signatures on a locked årsredovisning. The grant gates START
  # paths only (creating a request): a lapsed plan never stops a signer finishing a request already sent.
  signing: Final = "signing"


CAPABILITY = _Capability()

PAID_CAPABILITIES: tuple[CapabilityKey, ...] = (
  "ai",
  "bank_sync",
  "skatteverket",
  "email_send",
  "stripe_payments",
  "woocommerce_sync",
  "shopify_sync",
  "zettle_sync",
  # Trial-seeded and Stripe-synced like the rest. The owner-only dormancy rule (companies.entitlements) is off by
  # default: the key is kept and granted so the gate can be re-armed by env.
  "multi_user",
  # Trial-seeded since 2026-10-22 (paid plan only before).
  "collections",
  # Trial-seeded and Stripe-synced since 20261028130000.
  "signing",
)

# Paid capabilities a trial never includes: only a paying subscription or an operator grant unlocks them. Empty since
# 2026-10-22, when collections joined the trial; a lapsed trial still finishes the cases it opened.
PAID_PLAN_ONLY_CAPABILITIES: tuple[CapabilityKey, ...] = ()

# What the company-creation trial seeds: PAID_CAPABILITIES minus the paid-plan-only keys. The VALUES list of the
# seed_trial_capability_grants() trigger must match it (tests/integrity/test_pg_capability_grants.py pins it).
TRIAL_CAPABILITIES: tuple[CapabilityKey, ...] = tuple(k for k in PAID_CAPABILITIES if k not in PAID_PLAN_ONLY_CAPABILITIES)

# Run on services the hosted operator runs, so on a self-host they fall through to the grant lookup. collections runs
# behind Connect only (no own-credentials form): a self-host needs the `collections` scope on its connector key.
CONNECTOR_CAPABILITIES: tuple[CapabilityKey, ...] = ("bank_sync", "skatteverket", "org_lookup", "migration", "peppol", "collections")


def is_connector_capability(key: str) -> bool:
  return key in CONNECTOR_CAPABILITIES


MCP_TOOL_CAPABILITY_MAP: dict[str, CapabilityKey] = {
  "gnubok_send_invoice": "email_send",
  # Emails every employee a payslip link (operation salary-runs.send-payslips).
  "gnubok_send_payslips": "email_send",
  "gnubok_vat_declaration_submit": "skatteverket",
  "gnubok_agi_submit": "skatteverket",
  # Onboarding connect-link tools: gated like the links' targets.
  "gnubok_connect_bank": "bank_sync",
  # Agent-triggered PSD2 sync: a paid Enable Banking call per account.
  "gnubok_sync_bank": "bank_sync",
  "gnubok_connect_skatteverket": "skatteverket",
  # Sending a document for BankID signing (the signing request re-checks it).
  "gnubok_request_signature": "signing",
  "gnubok_request_arsredovisning_signatures": "signing",
  # The MCP document uploads are not here: they archive the underlag on any tier and skip only the paid OCR without
  # `ai`, as the dashboard upload and v1 POST /documents do.
}

PAID_OPERATION_CAPABILITY_MAP: dict[str, CapabilityKey] = {
  "send_invoice": "email_send",
  "send_payslips": "email_send",
  # The approved reminder batch emails the company's customers, like an invoice send.
  "reminder_daily_batch": "email_send",
  "submit_vat_declaration": "skatteverket",
  "submit_agi": "skatteverket",
  "request_signature": "signing",
  "request_arsredovisning_signatures": "signing",
}

# invoice-inbox is not here: the inbox, its own address and the digital mailboxes that deliver into it are open on
# every plan. Reading a document with AI is gated on `ai` where it runs (upload-and-extract stores an unread document
# without it, and the retry route refuses).
EXTENSION_REQUIRED_CAPABILITY: dict[str, CapabilityKey] = {}


def required_capability_for_extension(sector: str, slug: str) -> CapabilityKey | None:
  return EXTENSION_REQUIRED_CAPABILITY.get(f"{sector}/{slug}")


# Extension workspaces the sandbox company sees locked although they need no capability: their point is a connection
# to the outside (the inbox's own address, Kivra, Billo, Gmail) that an anonymous demo visitor must not open.
SANDBOX_LOCKED_EXTENSIONS: frozenset[str] = frozenset({"general/invoice-inbox"})


def extension_locked_in_sandbox(sector: str, slug: str) -> bool:
  """Whether the sandbox company sees this extension's workspace locked: one that needs a capability, or one listed
  in SANDBOX_LOCKED_EXTENSIONS."""
  return required_capability_for_extension(sector, slug) is not None or f"{sector}/{slug}" in SANDBOX_LOCKED_EXTENSIONS
