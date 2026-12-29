"""What a company has used of its bank payments in a month (src/lib/payments/usage.ts): every payment that reached the provider
(an order with a provider payment id) and every account one left from, in the month a signing sent it, never the month it was
drafted. A payment that ended unpaid before anybody signed it is not counted (counts_as_used_bank_payment). Read from the orders
the ledger already keeps: no second ledger of usage.

Payments are capped: BANK_PAYMENTS_INCLUDED_PER_MONTH a month, or the number an operator set in company_bank_payment_allowances,
plus BANK_PAYMENTS_PER_PACK for every pack bought on the subscription; a signing that would pass it is refused (allowance.py).
Accounts are counted for display only.

Once bank payments are billed per unit (FORTKNOX_USAGE_BILLING_KINDS lists bank_payment), more than what is included is offered:
the signing still stops at the included amount until the company asks for more and an operator opens the charge
(usage_consents). After that, payments above it cost the unit price and the hard stop moves up to BANK_PAYMENTS_SAFETY_CEILING.
Payment files (betalfil) never reach the provider and are not counted.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing import service as billing_service
from api.common.dates import stockholm_wall_time_to_utc, today_iso_stockholm
from api.settings import settings
from api.transactions.payments.order_status import counts_as_used_bank_payment

BANK_PAYMENTS_INCLUDED_PER_MONTH = 10
"""Payments per company and Stockholm calendar month, unless company_bank_payment_allowances says otherwise. A hard cap."""
BANK_ACCOUNTS_INCLUDED_PER_MONTH = 2
"""Accounts per company and month the plan includes: display only, never enforced."""
BANK_PAYMENTS_SAFETY_CEILING = 500
"""The hard monthly stop while payments above the included amount are billed: a guard against a runaway loop, not a price limit.
Below _USAGE_ROW_CAP, so the counter always sees the whole month it guards."""
BANK_PAYMENTS_PER_PACK = 100
"""Bank payments a month one bought pack adds."""
_USAGE_ROW_CAP = 1000

_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


@dataclass(frozen=True, slots=True)
class SentBankPayment:
  id: str
  cash_account_id: str | None


@dataclass(frozen=True, slots=True)
class BankPaymentsMonth:
  """The month's orders that reached the provider, and the company's cap: what the counter and the cap are read from."""

  period: str
  sent: tuple[SentBankPayment, ...]
  included_payments: int
  cap_payments: int
  extra_offered: bool
  billed_above_included: bool
  subscription_required: bool
  subscription_starting: bool


@dataclass(frozen=True, slots=True)
class BankPaymentsAllowance:
  """What a company may send a month, and what it is made of."""

  base: int
  """The number an operator set for the company, else the default."""
  packs: int
  """Packs on the company's Stripe subscription (the webhook keeps purchased_packs)."""
  included: int
  """base + packs x BANK_PAYMENTS_PER_PACK."""


def bank_payments_billed() -> bool:
  """Whether payments above the included amount are offered at the unit price."""
  return "bank_payment" in billing_service.billed_usage_kinds()


def bank_payments_cap(included: int, accepted: bool) -> int:
  """What is included, or the ceiling once extra payments are accepted."""
  return max(included, BANK_PAYMENTS_SAFETY_CEILING) if accepted else included


def is_usage_period(value: str | None) -> bool:
  """isUsagePeriod: a month as YYYY-MM."""
  return value is not None and _PERIOD.fullmatch(value) is not None


def current_usage_period() -> str:
  return today_iso_stockholm()[:7]


def usage_period_bounds(period: str) -> tuple[datetime, datetime]:
  """The month's bounds as instants: midnight Stockholm on the first, to midnight Stockholm on the next first."""
  year, month = (int(part) for part in period.split("-"))
  next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
  return (
    stockholm_wall_time_to_utc(f"{year:04d}-{month:02d}-01", "00:00"),
    stockholm_wall_time_to_utc(f"{next_year:04d}-{next_month:02d}-01", "00:00"),
  )


def allowance_of(row: Mapping[str, Any] | None) -> BankPaymentsAllowance:
  """The allowance a company_bank_payment_allowances row (or its absence) gives. While Fortknox is free the default is the
  safety ceiling, not the plan's included number."""
  monthly = row.get("monthly_payments") if row is not None else None
  included = BANK_PAYMENTS_SAFETY_CEILING if settings.EVERYTHING_FREE else BANK_PAYMENTS_INCLUDED_PER_MONTH
  base = included if monthly is None else int(monthly)
  packs = max(0, int((row.get("purchased_packs") if row is not None else None) or 0))
  return BankPaymentsAllowance(base=base, packs=packs, included=base + packs * BANK_PAYMENTS_PER_PACK)


async def read_bank_payments_allowance(session: AsyncSession, company_id: UUID) -> BankPaymentsAllowance:
  row = (
    (await session.execute(text("SELECT monthly_payments, purchased_packs FROM company_bank_payment_allowances WHERE company_id = :c"), {"c": company_id}))
    .mappings()
    .one_or_none()
  )
  return allowance_of(row)


async def included_bank_payments(session: AsyncSession, company_id: UUID) -> int:
  return (await read_bank_payments_allowance(session, company_id)).included


async def read_bank_payments_month(session: AsyncSession, company_id: UUID, period: str | None = None) -> BankPaymentsMonth:
  """Counted by submitted_at: the signing's claim, written right before the same request asks the provider to create the payment,
  and the moment the cap is checked. A new claim, after the bank cancelled the earlier payment, sets it again."""
  month = period if period is not None and is_usage_period(period) else current_usage_period()
  start, end = usage_period_bounds(month)
  rows = (
    await session.execute(
      text("""
        SELECT id, cash_account_id, status, signed_at FROM payment_orders
        WHERE company_id = :c AND provider_payment_id IS NOT NULL AND submitted_at >= :start AND submitted_at < :end
        LIMIT :cap
      """),
      {"c": company_id, "start": start, "end": end, "cap": _USAGE_ROW_CAP},
    )
  ).mappings()
  sent = tuple(
    SentBankPayment(id=str(row["id"]), cash_account_id=str(row["cash_account_id"]) if row["cash_account_id"] else None)
    for row in rows
    if counts_as_used_bank_payment(row)
  )
  included = await included_bank_payments(session, company_id)
  billed = bank_payments_billed()
  payer = await billing_service.read_company_payer_state(session, company_id) if billed else None
  offered = payer is not None and payer.payer is not None
  starting = payer is not None and not offered and payer.subscription_starting
  accepted = offered and billing_service.consent_covers((await billing_service.read_open_consents(session, company_id)).get("bank_payment"), "bank_payment")
  return BankPaymentsMonth(
    period=month,
    sent=sent,
    included_payments=included,
    cap_payments=bank_payments_cap(included, accepted),
    extra_offered=offered,
    billed_above_included=accepted,
    subscription_required=billed and not offered and not starting,
    subscription_starting=starting,
  )


async def get_bank_payments_usage(session: AsyncSession, company_id: UUID, period: str | None = None) -> dict[str, Any]:
  """getBankPaymentsUsage: BankPaymentsUsage as the route writes it."""
  month = await read_bank_payments_month(session, company_id, period)
  payments_sent = len(month.sent)
  accounts_used = len({row.cash_account_id for row in month.sent if row.cash_account_id})
  included = month.included_payments
  return {
    "period": month.period,
    "payments_sent": payments_sent,
    "accounts_used": accounts_used,
    "included_payments": included,
    "included_accounts": BANK_ACCOUNTS_INCLUDED_PER_MONTH,
    "cap_payments": month.cap_payments,
    "extra_offered": month.extra_offered,
    "billed_above_included": month.billed_above_included,
    "subscription_required": month.subscription_required,
    "subscription_starting": month.subscription_starting,
    "unit_price_ore": billing_service.USAGE_PRICES["bank_payment"].unit_price_ore or 0,
    "remaining_payments": max(0, month.cap_payments - payments_sent),
    "extra_payments": max(0, payments_sent - included),
    "extra_accounts": max(0, accounts_used - BANK_ACCOUNTS_INCLUDED_PER_MONTH),
  }
