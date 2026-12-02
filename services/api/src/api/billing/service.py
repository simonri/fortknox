"""Billing services. Stubs for the parts other modules need before billing is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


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
