"""Billing services. Stubs for the parts other modules need before billing is ported (PLAN 4.10)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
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
  company delete keeps working before billing lands: a company without a Stripe customer never reaches the stubs
  below."""
  row = (
    await session.execute(text("SELECT stripe_customer_id, stripe_subscription_id FROM company_subscriptions WHERE company_id = :c"), {"c": company_id})
  ).one_or_none()
  if row is None or not row.stripe_customer_id:
    return None
  return CompanyStripeRef(customer_id=row.stripe_customer_id, subscription_id=row.stripe_subscription_id)


def get_stripe() -> Any:
  """src/lib/stripe/client.ts getStripe: the platform's Stripe client."""
  raise PortStub("src/lib/stripe/client.ts:getStripe")


async def end_company_subscriptions(stripe: Any, company_id: UUID, ref: CompanyStripeRef) -> list[str]:
  """src/lib/stripe/company-subscription.ts endCompanySubscriptions: ends every live subscription of the company at
  once; the ids it ended. Raises on any Stripe error, so the caller can refuse to hide a company that would keep being
  charged."""
  raise PortStub("src/lib/stripe/company-subscription.ts:endCompanySubscriptions")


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
  raise PortStub("src/lib/stripe/customer-identity.ts:syncCompanyStripeIdentity")


# src/lib/usage/kinds.ts, ported ahead of billing by banking.delta.09 (value stub, RULINGS ruling 1): the kinds and which
# of them carry a price above zero. Billing keeps USAGE_PRICES itself.
USAGE_KINDS: tuple[str, ...] = ("bank_payment", "peppol_send", "kivra_send", "billo_send", "signing", "bank_account", "ai_document")
_PRICED_USAGE_KINDS = frozenset({"bank_payment", "peppol_send", "kivra_send", "signing", "bank_account"})


def billed_usage_kinds() -> set[str]:
  """src/lib/usage/kinds.ts billedUsageKinds: the kinds the monthly statements bill: FORTKNOX_USAGE_BILLING_KINDS,
  comma-separated kinds, or `*` for every priced kind. Unset or empty bills nothing, so a deploy alone never starts
  charging anyone. A listed kind without a price is ignored."""
  raw = settings.USAGE_BILLING_KINDS.strip()
  if not raw:
    return set()
  wanted = set(USAGE_KINDS) if raw == "*" else {kind.strip() for kind in raw.split(",")}
  return wanted & _PRICED_USAGE_KINDS


async def bank_accounts_selection_refusal(
  session: AsyncSession, company_id: UUID | str, connection_id: UUID | str, accounts: list[Mapping[str, Any]]
) -> dict[str, Any] | None:
  """src/lib/usage/gate.ts bankAccountsSelectionRefusal: the stop for a bank account selection at the live bank accounts
  the plan includes. `accounts` are what the selection will store on the connection. None when it may go ahead, else
  `{code, details, messageSv}`. Only called while 'bank_account' is billed (billed_usage_kinds)."""
  raise PortStub("src/lib/usage/gate.ts:bankAccountsSelectionRefusal")
