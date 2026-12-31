"""What is left of billing: Fortknox is free (docs/port/RULINGS.md 17), so Accounted's Stripe subscription billing and
usage metering are not ported. These are the answers other modules ask for: nobody pays, nothing is billed or capped,
and no company has a Stripe customer. Accounted's prices stay as the values its texts and tests are held to. The live
piece is get_stripe: the companies' own Stripe accounts run on it."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient

from api.settings import settings


@dataclass(frozen=True, slots=True)
class CompanyStripeRef:
  """src/lib/stripe/company-subscription.ts CompanyStripeRef: the company's Stripe customer and the subscription the
  company_subscriptions mirror holds."""

  customer_id: str
  subscription_id: str | None


async def read_company_stripe_ref(session: AsyncSession, company_id: UUID) -> CompanyStripeRef | None:
  """src/lib/stripe/company-subscription.ts readCompanyStripeRef: the company's mirror row; None when it never had a
  customer. Raises on a failed read. Ported ahead of billing by tenancy.delta.01 (it is one read of the mirror), so a
  company without a Stripe customer never reaches the refusals below."""
  row = (
    await session.execute(text("SELECT stripe_customer_id, stripe_subscription_id FROM company_subscriptions WHERE company_id = :c"), {"c": company_id})
  ).one_or_none()
  if row is None or not row.stripe_customer_id:
    return None
  return CompanyStripeRef(customer_id=row.stripe_customer_id, subscription_id=row.stripe_subscription_id)


@cache
def get_stripe() -> StripeClient:
  """src/lib/stripe/client.ts getStripe: the platform's one Stripe client, which the companies' own Stripe accounts run on
  (api.stripe_payments). Raises without a key, so a misconfiguration fails at the call. The SDK pins the API version; two
  retries are stripe-node's default, the Python SDK has none."""
  if not settings.STRIPE_SECRET_KEY:
    raise RuntimeError("STRIPE_SECRET_KEY is not configured")
  return StripeClient(settings.STRIPE_SECRET_KEY, max_network_retries=2)


async def end_company_subscriptions(stripe: Any, company_id: UUID, ref: CompanyStripeRef) -> list[str]:
  """src/lib/stripe/company-subscription.ts endCompanySubscriptions: ends every live subscription of the company at
  once; the ids it ended. Raises on any Stripe error, so the caller can refuse to hide a company that would keep being
  charged; here it always refuses, for only a company with a Stripe customer reaches it and Fortknox creates none."""
  raise RuntimeError("Fortknox has no Stripe billing")


# src/lib/stripe/customer-identity.ts BILLING_IDENTITY_COLUMNS: the company_settings columns the Stripe customer
# carries (value stub, RULINGS ruling 1).
BILLING_IDENTITY_COLUMNS: tuple[str, ...] = (
  "entity_type",
  "company_name",
  "org_number",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "country",
  "vat_registered",
  "vat_number",
)


def billing_identity_changed(before: dict[str, Any] | None, after: dict[str, Any] | None) -> bool:
  """src/lib/stripe/customer-identity.ts billingIdentityChanged: whether a settings save moved anything the Stripe
  customer carries (the one-line comparison, copied as the TS spells it so every settings save can ask it)."""
  return any((before or {}).get(column) != (after or {}).get(column) for column in BILLING_IDENTITY_COLUMNS)


async def sync_company_stripe_identity(session: AsyncSession, company_id: UUID | str) -> Any:
  """src/lib/stripe/customer-identity.ts syncCompanyStripeIdentity: write the company's current identity onto its
  existing Stripe customer (crm#1378); None for a company that never reached checkout."""
  return None


# src/lib/usage/kinds.ts, ported ahead of billing by banking.delta.09 and banking.api.13 (value stub, RULINGS ruling 1): the
# kinds, their prices and how a price is written.
USAGE_KINDS: tuple[str, ...] = ("bank_payment", "peppol_send", "kivra_send", "billo_send", "signing", "bank_account", "ai_document")


@dataclass(frozen=True, slots=True)
class UsagePrice:
  included_per_month: int | None
  """What a month includes; None when the kind has no included amount (not priced yet, or always included), or is included once."""
  unit_price_ore: int | None
  """Öre exkl. moms per unit above the included amount; None when not priced yet, 0 when always included."""
  included_once: int | None = None
  """What a company's first units include in all, never renewed by a new month (signed documents)."""


USAGE_PRICES: Mapping[str, UsagePrice] = MappingProxyType(
  {
    "bank_payment": UsagePrice(included_per_month=10, unit_price_ore=200),
    "peppol_send": UsagePrice(included_per_month=10, unit_price_ore=100),
    "kivra_send": UsagePrice(included_per_month=0, unit_price_ore=300),
    "billo_send": UsagePrice(included_per_month=None, unit_price_ore=0),
    "signing": UsagePrice(included_per_month=None, included_once=3, unit_price_ore=1000),
    "bank_account": UsagePrice(included_per_month=2, unit_price_ore=2000),
    "ai_document": UsagePrice(included_per_month=25, unit_price_ore=None),
  }
)


def is_priced_kind(kind: str) -> bool:
  """Whether the kind has a price above zero, so it can be billed at all."""
  return bool(USAGE_PRICES[kind].unit_price_ore)


def format_ore(ore: int) -> str:
  """ "2,00 kr" for 200 öre: the unit price in a sentence or on an invoice line (sv-SE grouping), without a float."""
  kronor, rest = divmod(abs(ore), 100)
  sign = "\u2212" if ore < 0 else ""
  return f"{sign}{kronor:,}".replace(",", "\u00a0") + f",{rest:02d} kr"


def billed_usage_kinds() -> set[str]:
  """src/lib/usage/kinds.ts billedUsageKinds: the kinds the monthly statements bill: FORTKNOX_USAGE_BILLING_KINDS,
  comma-separated kinds, or `*` for every priced kind. Unset or empty bills nothing, so a deploy alone never starts
  charging anyone. A listed kind without a price is ignored."""
  raw = settings.USAGE_BILLING_KINDS.strip()
  if not raw or settings.EVERYTHING_FREE:
    return set()
  wanted = set(USAGE_KINDS) if raw == "*" else {kind.strip() for kind in raw.split(",")}
  return {kind for kind in USAGE_KINDS if kind in wanted and is_priced_kind(kind)}


@dataclass(frozen=True, slots=True)
class CompanyPayerState:
  """src/lib/usage/paying.ts CompanyPayerState."""

  payer: Mapping[str, Any] | None
  """Who pays for use above what a month includes: `{kind: subscription | byra | agreement, teamName?}`."""
  subscription_starting: bool
  """No payer yet, but the company's subscription waits for its first charge."""


async def read_company_payer_state(session: AsyncSession, company_id: UUID) -> CompanyPayerState:
  """src/lib/usage/paying.ts readCompanyPayerState. Raises on a failed read. Only called while a kind is billed."""
  return CompanyPayerState(payer=None, subscription_starting=False)


@dataclass(frozen=True, slots=True)
class UsageConsent:
  """src/lib/usage/consent.ts UsageConsent: the charge above the included amount, opened for one company by an operator."""

  kind: str
  unit_price_ore: int
  included: int
  accepted_by: str | None
  accepted_at: str


async def read_open_consents(session: AsyncSession, company_id: UUID) -> dict[str, UsageConsent]:
  """src/lib/usage/consent.ts readOpenConsents: the company's open usage_consents rows, by kind. Raises on a failed read."""
  return {}


def consent_covers(consent: UsageConsent | None, kind: str) -> bool:
  """src/lib/usage/consent.ts consentCovers: whether an acceptance covers the kind at today's price (a price raised since needs
  a new row). Ported ahead with the prices."""
  price = USAGE_PRICES[kind].unit_price_ore
  return consent is not None and price is not None and price > 0 and consent.unit_price_ore >= price


async def bank_accounts_selection_refusal(
  session: AsyncSession, company_id: UUID | str, connection_id: UUID | str, accounts: list[Mapping[str, Any]]
) -> dict[str, Any] | None:
  """src/lib/usage/gate.ts bankAccountsSelectionRefusal: the stop for a bank account selection at the live bank accounts
  the plan includes. `accounts` are what the selection will store on the connection. None when it may go ahead, else
  `{code, details, messageSv}`. Only called while 'bank_account' is billed (billed_usage_kinds)."""
  return None


async def usage_gate_refusal(
  session: AsyncSession, company_id: UUID, kind: str, *, requested: int = 1, used: int | None = None, period: str | None = None
) -> dict[str, Any] | None:
  """src/lib/usage/gate.ts usageGateRefusal: the refusal `{code, details, messageSv, ...}` for `requested` more units of a
  kind, or None when they may go ahead."""
  return None
