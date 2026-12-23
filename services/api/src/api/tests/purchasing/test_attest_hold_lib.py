"""Port of src/lib/supplier-invoices/__tests__/attest-hold.test.ts (4), on real policy and settings rows: a read that
fails is the policy table gone inside the test's transaction."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.models.user import User
from api.supplier_invoices.attest_hold import read_attest_hold
from api.tests.banking.categorize_fakes import set_settings
from api.tests.purchasing.si_fakes import add_attest_policy
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

WARNING = "attest policy read for a supplier invoice list failed"


def invoice(**over: Any) -> dict[str, Any]:
  amounts = {"total": Decimal(50000), "total_sek": Decimal(50000), "exchange_rate": None}
  return {"user_id": str(uuid4()), "approved_at": None, "is_credit_note": False, "currency": "SEK", **amounts, **over}


async def hide_policies(session: AsyncSession) -> None:
  await session.execute(text("ALTER TABLE company_attest_policies RENAME TO company_attest_policies_hidden"))


async def test_holds_an_unattested_invoice_at_or_above_the_threshold(session: AsyncSession, company: UUID, user: User) -> None:
  await set_settings(session, company, accounting_method="accrual")
  await add_attest_policy(session, company, [user], threshold_amount=Decimal(10000))
  holds = await read_attest_hold(session, company)
  assert holds(invoice()) is True
  assert holds(invoice(total=Decimal(2000), total_sek=Decimal(2000))) is False
  assert holds(invoice(approved_at="2026-11-01T10:00:00Z")) is False


async def test_holds_nothing_under_kontantmetoden_or_without_a_policy(session: AsyncSession, company: UUID, user: User) -> None:
  await set_settings(session, company, accounting_method="accrual")
  assert (await read_attest_hold(session, company))(invoice()) is False
  await add_attest_policy(session, company, [user])
  assert (await read_attest_hold(session, company))(invoice()) is True
  await set_settings(session, company, accounting_method="cash")
  assert (await read_attest_hold(session, company))(invoice()) is False


async def test_answers_not_held_when_it_cannot_read_the_policy_and_logs_it(session: AsyncSession, company: UUID) -> None:
  await hide_policies(session)
  with structlog.testing.capture_logs() as logs:
    holds = await read_attest_hold(session, company)
  assert holds(invoice()) is False
  assert [(entry["event"], entry["company_id"]) for entry in logs if entry["log_level"] == "warning"] == [(WARNING, str(company))]


async def test_raises_when_strict(session: AsyncSession, company: UUID) -> None:
  await hide_policies(session)
  with structlog.testing.capture_logs() as logs, pytest.raises(DBAPIError):
    await read_attest_hold(session, company, strict=True)
  assert WARNING not in [entry["event"] for entry in logs]
