"""A company's month of bank payments for the usage and allowance suites: real payment_orders rows walked to the bank, the
operator's allowance row, and what billing answers about who pays (stubs of api.billing.service until billing lands)."""

import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.billing import service as billing_service
from api.settings import settings
from api.tests.banking.payment_order_seed import DEBTOR
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OCTOBER = datetime(2026, 10, 12, 8, tzinfo=UTC)
_FIRST_DAY = date(2026, 10, 1).toordinal()


class PaymentsMonth:
  def __init__(self, session: AsyncSession, company: UUID, user_id: UUID, account: UUID) -> None:
    self.session, self.company, self.user_id, self.account = session, company, user_id, account
    self._days = 0

  async def order(self, *, sent: datetime | None = OCTOBER, **options: Any) -> str:
    return (await self.orders([sent], **options))[0]

  async def orders(
    self,
    sent: Iterable[datetime | None],
    *,
    account: UUID | None = None,
    created: datetime | None = None,
    ended: str | None = None,
    signed: bool = False,
    reached: bool = True,
  ) -> list[str]:
    """One order per instant in `sent`: drafted at `created`, claimed by a signing then (never when None), given a
    provider payment unless it never `reached` the bank, and ended as `ended`."""
    rows = []
    for at in sent:
      self._days += 1
      rows.append(
        {
          "id": uuid4(),
          "c": self.company,
          "u": self.user_id,
          # One skattekonto order may be open per date.
          "day": date.fromordinal(_FIRST_DAY + self._days),
          "cash": account or self.account,
          "debtor": json.dumps(DEBTOR),
          "key": str(uuid4()),
          "created": created or OCTOBER,
          "sent": at,
          "ended": ended,
          "signed": OCTOBER if signed else None,
          "reached": reached,
        }
      )
    await self.session.execute(
      text("""
        INSERT INTO payment_orders (
          id, company_id, user_id, purpose, status, amount, currency, requested_execution_date, cash_account_id, debtor_snapshot,
          payee_type, payee_bankgiro, payee_name, payee_source, reference_type, reference, idempotency_key, created_at)
        VALUES (:id, :c, :u, 'skattekonto', 'draft', 737.5, 'SEK', :day, :cash, CAST(:debtor AS jsonb),
                'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'ocr', '1655446688087', :key, :created)
      """),
      rows,
    )
    await self.session.execute(text("UPDATE payment_orders SET status = 'approved' WHERE id = :id"), rows)
    claimed = [row for row in rows if row["sent"] is not None]
    if claimed:
      await self.session.execute(
        text("""
          UPDATE payment_orders SET status = 'submitted', provider = 'open_payments', submitted_at = :sent,
            provider_payment_id = CASE WHEN :reached THEN 'pay-' || id END
          WHERE id = :id
        """),
        claimed,
      )
    if ended:
      await self.session.execute(text("UPDATE payment_orders SET status = :ended, signed_at = :signed WHERE id = :id"), rows)
    return [str(row["id"]) for row in rows]

  async def sent(self, count: int, **options: Any) -> list[str]:
    return await self.orders([OCTOBER] * count, **options)

  async def allow(self, monthly_payments: int | None, purchased_packs: int = 0) -> None:
    await self.session.execute(
      text("INSERT INTO company_bank_payment_allowances (company_id, monthly_payments, purchased_packs) VALUES (:c, :n, :p)"),
      {"c": self.company, "n": monthly_payments, "p": purchased_packs},
    )


def bill_bank_payments(monkeypatch: pytest.MonkeyPatch, *, paying: bool = False, starting: bool = False, accepted: bool = False) -> None:
  """Bank payments are billed per unit: whether the company has a payer, a subscription that waits for its first charge, and an
  open charge (usage_consents) at today's price."""

  async def payer_state(*_: Any) -> billing_service.CompanyPayerState:
    return billing_service.CompanyPayerState(payer={"kind": "subscription"} if paying else None, subscription_starting=starting)

  async def open_consents(*_: Any) -> dict[str, billing_service.UsageConsent]:
    consent = billing_service.UsageConsent(kind="bank_payment", unit_price_ore=200, included=10, accepted_by="u1", accepted_at="2026-10-02T08:00:00Z")
    return {"bank_payment": consent} if accepted else {}

  monkeypatch.setattr(settings, "USAGE_BILLING_KINDS", "bank_payment")
  monkeypatch.setattr(billing_service, "read_company_payer_state", payer_state)
  monkeypatch.setattr(billing_service, "read_open_consents", open_consents)
