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
  peppol: Final = "peppol"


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
)

CONNECTOR_CAPABILITIES: tuple[CapabilityKey, ...] = ("bank_sync", "skatteverket", "org_lookup", "migration", "peppol")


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
  # AI document OCR: the inbox's paid extraction, reachable via MCP.
  "gnubok_create_document_upload": "ai",
  "gnubok_complete_document_upload": "ai",
  "gnubok_upload_document": "ai",
}

PAID_OPERATION_CAPABILITY_MAP: dict[str, CapabilityKey] = {
  "send_invoice": "email_send",
  "send_payslips": "email_send",
  "submit_vat_declaration": "skatteverket",
  "submit_agi": "skatteverket",
}

EXTENSION_REQUIRED_CAPABILITY: dict[str, CapabilityKey] = {"general/invoice-inbox": "ai"}


def required_capability_for_extension(sector: str, slug: str) -> CapabilityKey | None:
  return EXTENSION_REQUIRED_CAPABILITY.get(f"{sector}/{slug}")
