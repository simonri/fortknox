"""Port of src/lib/invoices/__tests__/amount-to-pay-fields.test.ts."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.amount_to_pay_fields import invoice_amount_to_pay_fields, with_amount_to_pay
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

D = Decimal


def fields(company: bool | None, **row: Any) -> tuple[Any, Any]:
  answer = invoice_amount_to_pay_fields({"total": D("4.38"), "currency": "SEK", **row}, None if company is None else {"ore_rounding": company})
  assert list(answer) == ["amount_to_pay", "ore_rounding_amount"]
  return answer["amount_to_pay"], answer["ore_rounding_amount"]


class TestInvoiceAmountToPayFields:
  def test_follows_the_invoices_own_choice_not_the_companys(self) -> None:
    assert fields(True, ore_rounding=False) == (D("4.38"), 0)
    assert fields(False, ore_rounding=True) == (4, D("-0.38"))

  def test_mirrors_the_original_on_a_credit_note(self) -> None:
    assert fields(None, total=D("-4.38"), ore_rounding=True, credited_invoice_id="inv-1") == (-4, D("0.38"))

  def test_takes_the_rot_rut_deduction_off_after_rounding(self) -> None:
    assert fields(None, total=D("1000.4"), ore_rounding=True, deduction_total=D(300)) == (700, D("-0.4"))

  def test_never_rounds_a_foreign_currency_invoice(self) -> None:
    assert fields(None, currency="EUR", ore_rounding=True) == (D("4.38"), 0)


@pytest.mark.asyncio
class TestWithAmountToPay:
  DRAFT: dict[str, Any] = {"total": D("4.38"), "currency": "SEK", "ore_rounding": None}

  async def test_does_not_read_the_company_setting_when_every_row_has_its_own_choice(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    row = {**self.DRAFT, "id": "a", "ore_rounding": False}
    assert await with_amount_to_pay(session, company, [row]) == [{**row, "amount_to_pay": D("4.38"), "ore_rounding_amount": 0}]

  async def test_computes_a_draft_without_a_choice_with_the_companys_setting_on_by_default(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert (await with_amount_to_pay(session, company, [self.DRAFT]))[0]["amount_to_pay"] == 4
    await upsert_settings(session, company, user.id, ore_rounding=False)
    assert (await with_amount_to_pay(session, company, [self.DRAFT]))[0]["amount_to_pay"] == D("4.38")

  async def test_raises_instead_of_guessing_when_the_company_setting_cannot_be_read(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    with pytest.raises(Exception, match='relation "company_settings" does not exist'):
      await with_amount_to_pay(session, company, [self.DRAFT])
