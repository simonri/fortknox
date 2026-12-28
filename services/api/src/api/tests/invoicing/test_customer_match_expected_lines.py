"""Port of src/lib/invoices/__tests__/customer-match-expected-lines.test.ts (9 cases): the rows the staged preview of a
single bank-row-to-invoice match shows (crm#1813) are the rows the approval posts.

Every case books the same row and invoice through book_customer_bank_match with the engine faked (`mi`), and compares the
lines it hands the engine with the preview's. A preview that drifts from the booking is worse than none."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import invoice_entries
from api.bookkeeping.fiscal_year_service import OperationContext
from api.invoices.book_customer_bank_match import book_customer_bank_match
from api.invoices.customer_match_expected_lines import customer_match_expected_lines
from api.invoices.match_payment_plan import plan_transaction_invoice_match
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.invoices.sale_first import SALE_FIRST_NOT_REQUIRED
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.banking.match_fakes import Recorder, insert_invoice, insert_items, recorder
from api.tests.banking.test_transaction_match_invoice_route import MI, issued, mi
from api.tests.invoicing.conftest import insert_customer, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["mi", "recorder"]

# The mi fixture replaces the kontantmetoden builder; the last booking case runs the real one.
CREATE_INVOICE_CASH_ENTRY = invoice_entries.create_invoice_cash_entry


class World:
  tx: UUID
  invoice: UUID

  def __init__(self, session: AsyncSession, company: UUID, user: User, mi: MI) -> None:
    self.session, self.company, self.user, self.mi = session, company, user, mi

  async def seed(self, *, amount: Any = 1500, method: str = "accrual", receivable: Any = 1500, cash_account: UUID | None = None, **invoice: Any) -> None:
    """The bank row, and the invoice whose verifikat carries `receivable` on 1510 (None: never booked)."""
    session, company, user = self.session, self.company, self.user
    await upsert_settings(session, company, user.id, accounting_method=method, entity_type="aktiebolag")
    if receivable is not None:
      invoice["journal_entry_id"] = await issued(session, company, user, receivable, [("3001", receivable)])
    customer = await insert_customer(session, company, user.id, "Kund AB")
    self.invoice = await insert_invoice(
      session,
      company,
      user.id,
      **{"total": 1500, "subtotal": 1200, "vat_amount": 300, "invoice_number": "F-1", "invoice_date": date(2024, 6, 1), "customer_id": customer, **invoice},
    )
    async with replica(session):
      self.tx = await insert_transaction(
        session, company, user.id, amount=amount, tx_date=date(2024, 6, 15), category="income_products", cash_account_id=cash_account
      )

  async def preview(self) -> dict[str, Any] | None:
    """The preview, built as the staging builds it: from its own plan of the pair."""
    transaction = await select_one(self.session, "SELECT * FROM transactions WHERE id = :t", {"t": self.tx})
    invoice = await select_invoice_with_customer_and_items(self.session, str(self.invoice), self.company)
    assert transaction is not None
    assert invoice is not None
    plan = await plan_transaction_invoice_match(self.session, transaction, invoice, {})
    assert plan["ok"], plan
    return await customer_match_expected_lines(self.session, self.company, structlog.get_logger("test"), transaction, invoice, plan, SALE_FIRST_NOT_REQUIRED)

  async def booked(self) -> list[dict[str, Any]]:
    """The lines the booking hands the engine for the same pair."""
    ctx = OperationContext(session=self.session, company_id=self.company, user_id=self.user.id, log=structlog.get_logger("test"))
    outcome = await book_customer_bank_match(ctx, {"transactionId": self.tx, "invoiceId": self.invoice, "overrideVia": "dashboard_force"})
    assert outcome["ok"], outcome
    [(_, _, input_)] = self.mi.created
    return [
      {
        "account_number": line["account_number"],
        "description": line.get("line_description") or "",
        "debit": line["debit_amount"],
        "credit": line["credit_amount"],
      }
      for line in input_["lines"]
    ]


@pytest.fixture
def w(session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder) -> World:
  mi.rate = {"rate": Decimal("10.4"), "date": "2024-06-14"}
  return World(session, company, user, mi)


def amounts(shown: dict[str, Any] | None) -> list[tuple[str, Any, Any]]:
  assert shown is not None
  return [(line["account_number"], line["debit"], line["credit"]) for line in shown["expected_lines"]]


class TestThePreviewIsWhatTheApprovalPosts:
  async def test_a_kronor_invoice_paid_in_full_bank_against_1510(self, w: World) -> None:
    await w.seed()
    shown = await w.preview()
    assert amounts(shown) == [("1930", 1500, 0), ("1510", 0, 1500)]
    assert shown is not None
    assert shown["expected_lines_balanced"] is True
    assert shown["expected_lines"] == await w.booked()

  @pytest.mark.parametrize(
    ("rate", "receivable", "difference"),
    [
      # 100 USD booked at 10.46 (1 046 kr on 1510), paid with 1 040 kr at 10.40: a kursförlust.
      pytest.param("10.46", 1046, ("7960", 6, 0), id="paid_below_its_booked_value_the_kursforlust_is_on_the_preview"),
      pytest.param("10.31", 1031, ("3960", 0, 9), id="paid_above_its_booked_value_the_kursvinst_is_on_the_preview"),
    ],
  )
  async def test_a_foreign_invoice_paid_in_kronor(self, w: World, rate: str, receivable: int, difference: tuple[str, int, int]) -> None:
    await w.seed(amount=1040, receivable=receivable, currency="USD", exchange_rate=Decimal(rate), total=100, subtotal=100, vat_amount=0, remaining_amount=100)
    shown = await w.preview()
    assert shown is not None
    assert shown["expected_lines_balanced"] is True
    assert sorted(amounts(shown)) == sorted([("1930", 1040, 0), ("1510", 0, receivable), difference])
    assert shown["expected_lines"] == await w.booked()

  async def test_a_whole_krona_payment_of_an_ore_total_the_oresavrundning_is_on_the_preview(self, w: World) -> None:
    await w.seed(receivable=Decimal("1500.4"), total=Decimal("1500.4"), remaining_amount=Decimal("1500.4"))
    shown = await w.preview()
    assert shown is not None
    assert "3740" in [line["account_number"] for line in shown["expected_lines"]]
    assert shown["expected_lines"] == await w.booked()

  async def test_the_bank_leg_is_the_rows_own_settlement_account(self, w: World) -> None:
    # A second account, so the row's own is not merely the company's only one.
    await insert_cash_account(w.session, w.company, ledger_account="1930", is_primary=True)
    await w.seed(cash_account=await insert_cash_account(w.session, w.company, ledger_account="1940"))
    assert amounts(await w.preview())[0] == ("1940", 1500, 0)

  async def test_kontantmetoden_an_invoice_never_booked_paid_in_full_revenue_and_moms_no_1510(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(invoice_entries, "create_invoice_cash_entry", CREATE_INVOICE_CASH_ENTRY)
    await w.seed(method="cash", receivable=None, vat_treatment="standard_25", vat_rate=25)
    await insert_items(w.session, w.invoice, [{"quantity": 1, "unit_price": 1200, "line_total": 1200, "vat_rate": 25, "vat_amount": 300}])
    shown = await w.preview()
    assert shown is not None
    assert shown["expected_lines_balanced"] is True
    assert amounts(shown) == [("1930", 1500, 0), ("3001", 0, 1200), ("2611", 0, 300)]
    assert shown["expected_lines"] == await w.booked()


class TestAPreviewNeverRefuses:
  async def test_answers_none_when_the_accounting_method_cannot_be_read(self, w: World) -> None:
    await w.seed()
    await w.session.execute(text("ALTER TABLE company_settings RENAME COLUMN accounting_method TO accounting_method_gone"))
    assert await w.preview() is None
    # The staging goes on in the same transaction.
    await w.session.execute(text("ALTER TABLE company_settings RENAME COLUMN accounting_method_gone TO accounting_method"))

  async def test_answers_none_for_a_shape_the_booking_refuses(self, w: World) -> None:
    """Kontantmetoden, a part payment of a never-booked invoice."""
    await w.seed(amount=500, method="cash", receivable=None)
    assert await w.preview() is None

  async def test_answers_none_when_a_foreign_invoice_has_no_booking_rate_where_the_booking_refuses(self, w: World) -> None:
    await w.seed(amount=1040, receivable=None, currency="USD", exchange_rate=None, total=100, subtotal=100, vat_amount=0, remaining_amount=100)
    assert await w.preview() is None
