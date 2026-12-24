"""Who may pay through the bank from this installation (src/lib/payments/orders/switched-on.ts, banking.api.16).

Stub (PLAN 4.10) for salary.api.11 (api.salary.payment.pay_via_bank).
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def open_payments_door(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """openPaymentsDoor: `{"ok": True, "provider"}` for a company that may pay through the bank, or `{"ok": False,
  "reason": "no_provider" | "not_in_pilot" | "subscription"}`. The sandbox check stays with the callers."""
  raise PortStub("src/lib/payments/orders/switched-on.ts:openPaymentsDoor")
