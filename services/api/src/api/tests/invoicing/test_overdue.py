"""Port of src/lib/invoices/__tests__/overdue.test.ts. The filters are run against Postgres and held to the row predicates."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.overdue import (
  OVERDUE_INVOICE_SQL,
  OWED_INVOICES_SQL,
  effective_invoice_status,
  invoice_days_overdue,
  is_invoice_overdue,
  is_invoice_owed,
  reported_status_filter,
)
from api.tests.fixtures.pg import seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-13"
OWED_STATUSES = ("sent", "overdue", "partially_paid")


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "status": "sent",
    "due_date": "2026-10-01",
    "remaining_amount": 1250,
    "document_type": "invoice",
    "credited_invoice_id": None,
    **overrides,
  }


class TestIsInvoiceOwed:
  def test_an_issued_faktura_in_an_owed_status_with_money_left_whatever_the_due_date(self) -> None:
    for status in OWED_STATUSES:
      for due_date in ("2026-10-01", "2027-01-31", None):
        assert is_invoice_owed(invoice(status=status, due_date=due_date))

  def test_counts_a_missing_remainder_or_document_type_as_owed(self) -> None:
    assert is_invoice_owed({"status": "partially_paid"})
    assert is_invoice_owed(invoice(document_type=None, remaining_amount=None))

  def test_never_a_settled_remainder_a_credit_note_another_document_or_another_status(self) -> None:
    assert not is_invoice_owed(invoice(status="partially_paid", remaining_amount=0))
    assert not is_invoice_owed(invoice(remaining_amount=-10))
    assert not is_invoice_owed(invoice(credited_invoice_id="orig"))
    assert not is_invoice_owed(invoice(total=-500))
    for document_type in ("proforma", "delivery_note", "quote"):
      assert not is_invoice_owed(invoice(document_type=document_type))
    for status in ("draft", "paid", "cancelled", "credited", "written_off"):
      assert not is_invoice_owed(invoice(status=status))

  def test_is_what_is_invoice_overdue_reads_past_the_due_date(self) -> None:
    others: list[dict[str, Any]] = [{"remaining_amount": 0}, {"credited_invoice_id": "orig"}, {"document_type": "proforma"}, {"status": "paid"}]
    for row in [invoice(), invoice(status="partially_paid"), *(invoice(**other) for other in others)]:
      assert is_invoice_overdue(row, TODAY) == is_invoice_owed(row)


class TestIsInvoiceOverdue:
  def test_a_sent_invoice_past_its_due_date_with_money_left_no_reminder_needed(self) -> None:
    assert is_invoice_overdue(invoice(), TODAY)

  def test_covers_a_partly_paid_invoice_whose_remainder_is_past_due(self) -> None:
    assert is_invoice_overdue(invoice(status="partially_paid", remaining_amount=300), TODAY)

  def test_reads_the_legacy_stored_overdue_by_the_date_too(self) -> None:
    assert is_invoice_overdue(invoice(status="overdue"), TODAY)
    assert not is_invoice_overdue(invoice(status="overdue", due_date="2026-11-01"), TODAY)

  def test_not_overdue_on_the_due_date_itself_only_from_the_day_after(self) -> None:
    assert not is_invoice_overdue(invoice(due_date=TODAY), TODAY)
    assert is_invoice_overdue(invoice(due_date="2026-10-12"), TODAY)

  @pytest.mark.parametrize("status", ["paid", "cancelled", "credited", "draft"])
  def test_never_reads_a_closed_or_draft_invoice_as_overdue(self, status: str) -> None:
    assert not is_invoice_overdue(invoice(status=status), TODAY)

  def test_never_reads_a_settled_remainder_a_credit_note_or_a_non_faktura_as_overdue(self) -> None:
    assert not is_invoice_overdue(invoice(remaining_amount=0), TODAY)
    assert not is_invoice_overdue(invoice(remaining_amount=-10), TODAY)
    assert not is_invoice_overdue(invoice(credited_invoice_id="orig"), TODAY)
    for document_type in ("proforma", "delivery_note", "quote"):
      assert not is_invoice_overdue(invoice(document_type=document_type), TODAY)

  def test_treats_a_missing_remainder_or_document_type_as_an_owed_faktura(self) -> None:
    assert is_invoice_overdue({"status": "sent", "due_date": "2026-10-01"}, TODAY)
    assert is_invoice_overdue(invoice(document_type=None, remaining_amount=None), TODAY)

  def test_false_without_a_due_date(self) -> None:
    assert not is_invoice_overdue(invoice(due_date=None), TODAY)


class TestInvoiceDaysOverdue:
  def test_counts_calendar_days_after_the_due_date_at_least_1(self) -> None:
    assert invoice_days_overdue("2026-10-12", TODAY) == 1
    assert invoice_days_overdue("2026-09-13", TODAY) == 30
    assert invoice_days_overdue(TODAY, TODAY) == 1

  def test_not_shifted_by_the_dst_change_inside_the_span(self) -> None:
    assert invoice_days_overdue("2026-10-20", "2026-10-27") == 7


class TestEffectiveInvoiceStatus:
  def test_a_sent_invoice_past_due_is_overdue_a_stored_overdue_no_longer_past_due_is_sent(self) -> None:
    assert effective_invoice_status(invoice(), TODAY) == "overdue"
    assert effective_invoice_status(invoice(due_date="2026-11-01"), TODAY) == "sent"
    assert effective_invoice_status(invoice(status="overdue", due_date="2026-11-01"), TODAY) == "sent"
    assert effective_invoice_status(invoice(status="overdue", remaining_amount=0), TODAY) == "sent"

  @pytest.mark.parametrize("status", ["draft", "paid", "partially_paid", "cancelled", "credited"])
  def test_keeps_every_other_status_as_stored_partly_paid_included(self, status: str) -> None:
    assert effective_invoice_status(invoice(status=status), TODAY) == status

  def test_never_reports_a_sent_proforma_or_credit_note_as_overdue(self) -> None:
    assert effective_invoice_status(invoice(document_type="proforma"), TODAY) == "sent"
    assert effective_invoice_status(invoice(credited_invoice_id="orig"), TODAY) == "sent"

  def test_a_credit_note_imported_without_a_link_is_never_overdue(self) -> None:
    imported = invoice(due_date="2026-01-01", remaining_amount=None, total=-500)
    assert not is_invoice_overdue(imported, TODAY)
    assert effective_invoice_status(imported, TODAY) == "sent"


@pytest.mark.asyncio
class TestTheFilters:
  @staticmethod
  async def seed(session: AsyncSession) -> tuple[UUID, Sequence[dict[str, Any]]]:
    """Every row the filters tell apart: each owed and closed status, before, on and after the due date, settled, proforma,
    linked and unlinked credit note."""
    s = await seed_company(session)
    customer = await insert_customer(session, s.company_id, s.user_id)

    async def row(status: str = "sent", due: str = "2026-10-01", **columns: Any) -> UUID:
      values = {"customer_id": customer, "remaining_amount": Decimal(1250), "due_date": date.fromisoformat(due), "invoice_number": str(uuid4()), **columns}
      return await insert_invoice(session, s.company_id, s.user_id, status=status, **values)

    original = await row(status="credited", remaining_amount=Decimal(0))
    for status in (*OWED_STATUSES, "draft", "paid", "cancelled"):
      for due in ("2026-10-12", TODAY, "2026-11-01"):
        await row(status, due)
    for status in ("sent", "overdue"):
      await row(status, paid_amount=Decimal(12500), remaining_amount=Decimal(0))
      await row(status, document_type="proforma")
      await row(status, credited_invoice_id=original, subtotal=Decimal(0), vat_amount=Decimal(0), total=Decimal(0))
      await row(status, subtotal=Decimal(-400), vat_amount=Decimal(-100), total=Decimal(-500))
    rows = (await session.execute(text("SELECT * FROM invoices WHERE company_id = :c"), {"c": s.company_id})).mappings()
    return s.company_id, [dict(r) for r in rows]

  @staticmethod
  async def ids(session: AsyncSession, company_id: UUID, condition: str, params: dict[str, Any]) -> set[UUID]:
    found = await session.execute(text(f"SELECT id FROM invoices WHERE company_id = :c AND {condition}"), {"c": company_id, **params})
    return set(found.scalars())

  async def test_the_owed_and_overdue_filters_keep_the_rows_the_predicates_accept(self, session: AsyncSession) -> None:
    company_id, rows = await self.seed(session)
    owed = await self.ids(session, company_id, OWED_INVOICES_SQL, {})
    assert owed == {r["id"] for r in rows if is_invoice_owed(r)}
    assert len(owed) == 9
    overdue = await self.ids(session, company_id, OVERDUE_INVOICE_SQL, {"today": TODAY})
    assert overdue == {r["id"] for r in rows if is_invoice_overdue(r, TODAY)}
    assert len(overdue) == 3

  async def test_overdue_is_the_derived_overdue_set(self, session: AsyncSession) -> None:
    company_id, rows = await self.seed(session)
    overdue = await self.ids(session, company_id, *reported_status_filter("overdue", TODAY))
    assert overdue == {r["id"] for r in rows if is_invoice_overdue(r, TODAY)}
    assert {r["status"] for r in rows if r["id"] in overdue} == set(OWED_STATUSES)

  async def test_sent_and_overdue_split_the_stored_pair_as_the_reported_status_does(self, session: AsyncSession) -> None:
    company_id, rows = await self.seed(session)
    sent = await self.ids(session, company_id, *reported_status_filter("sent", TODAY))
    overdue = await self.ids(session, company_id, *reported_status_filter("overdue", TODAY))
    pair = [r for r in rows if r["status"] in ("sent", "overdue")]
    assert sent == {r["id"] for r in pair if effective_invoice_status(r, TODAY) == "sent"}
    assert sent.isdisjoint(overdue)
    assert sent | overdue >= {r["id"] for r in pair}

  async def test_every_other_status_is_the_stored_one(self, session: AsyncSession) -> None:
    company_id, rows = await self.seed(session)
    for status in ("partially_paid", "draft", "credited"):
      assert await self.ids(session, company_id, *reported_status_filter(status, TODAY)) == {r["id"] for r in rows if r["status"] == status}

  @pytest.mark.parametrize("status", ["overdue", "sent"])
  async def test_refuses_a_date_that_is_not_yyyy_mm_dd(self, status: str) -> None:
    with pytest.raises(ValueError, match="invalid date"):
      reported_status_filter(status, "13/10/2026")
