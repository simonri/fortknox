"""The month's bank payments against the plan (src/lib/payments/usage.ts, banking.api.17).

Stub (PLAN 4.10): needed by banking.api.10 (allowance.request_more_bank_payments, GET /payments/usage); is_usage_period is
ported early for the route."""

import re
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


def is_usage_period(value: str | None) -> bool:
  """isUsagePeriod: a month as YYYY-MM."""
  return value is not None and _PERIOD.fullmatch(value) is not None


async def get_bank_payments_usage(session: AsyncSession, company_id: UUID, period: str | None = None) -> dict[str, Any]:
  """getBankPaymentsUsage: BankPaymentsUsage as written (`period`, `payments_sent`, `included_payments`, `cap_payments`,
  `extra_offered`, `billed_above_included`, `unit_price_ore`, ...)."""
  raise PortStub("src/lib/payments/usage.ts:getBankPaymentsUsage")
