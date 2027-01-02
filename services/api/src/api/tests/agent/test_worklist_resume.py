"""Port of src/lib/worklist/__tests__/resume.test.ts. The list's cases run on real rows."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.agent.worklist.resume import (
  RESUME_MAX_ROWS,
  RESUME_QUOTE_SCAN,
  invoice_resume_item,
  is_salary_run_late,
  list_resume_items,
  merge_resume_items,
  quote_resume_item,
)
from api.tests.agent.worklist_world import OTHER, Work
from sqlalchemy import text

type Row = dict[str, Any]

TODAY = "2026-10-14"
NOW = datetime(2026, 10, 14, 10, tzinfo=UTC)


def item(ref: str, updated_at: str, **more: Any) -> Any:
  return {"kind": "journal_draft", "ref": ref, "href": "/bookkeeping/x", "context": None, "updated_at": f"{updated_at}T10:00:00Z", **more}


def refs(items: list[Any]) -> list[str]:
  return [row["ref"] for row in items]


class TestMerge:
  def test_the_latest_touched_first_and_the_input_untouched(self) -> None:
    items = [item("a", "2026-07-01"), item("b", "2026-07-03"), item("c", "2026-07-02")]
    assert refs(merge_resume_items(items)) == ["b", "c", "a"]
    assert refs(items) == ["a", "b", "c"]

  def test_late_items_above_newer_ones_the_latest_first_among_them(self) -> None:
    items = [item("plain", "2026-07-22", late=False), item("late-old", "2026-06-10", late=True), item("late-new", "2026-07-10", late=True)]
    assert refs(merge_resume_items(items)) == ["late-new", "late-old", "plain"]

  def test_caps_the_list(self) -> None:
    items = [item(f"r{day}", f"2026-07-0{day}") for day in range(1, 8)]
    assert refs(merge_resume_items(items)) == ["r7", "r6", "r5"]
    assert RESUME_MAX_ROWS == 3


@pytest.mark.parametrize(("period", "late"), [((2026, 5), True), ((2026, 6), False), ((2026, 7), False), ((2025, 12), True), ((2025, 7), True)])
def test_a_salary_run_two_months_past_its_period_is_late(period: tuple[int, int], late: bool) -> None:
  assert is_salary_run_late(*period, datetime(2026, 7, 23, 12, tzinfo=UTC)) is late


def invoice_row(**more: Any) -> Row:
  row = {"id": "inv-1", "invoice_number": None, "invoice_date": TODAY, "total": Decimal(1250), "currency": "SEK"}
  return {**row, "updated_at": "2026-10-14T08:00:00Z", "customer_name": "Kund AB", **more}


def quote(**more: Any) -> Any:
  row = {"id": "q-1", "invoice_number": "OF-002", "status": "draft", "quote_status": "open", "valid_until": "2026-10-22"}
  amounts = {"subtotal": Decimal(4000), "total": Decimal(5000), "currency": "SEK"}
  rest = {"updated_at": "2026-10-14T09:00:00Z", "customer_name": "Kund AB", "conversions": None, "orders": None}
  return quote_resume_item({**row, **amounts, **rest, **more}, TODAY)


class TestInvoice:
  def test_an_unnumbered_draft_is_a_draft_never_late(self) -> None:
    assert invoice_resume_item(invoice_row(invoice_date="2026-09-01"), TODAY) == {
      "kind": "invoice_draft",
      "ref": "invoice:inv-1",
      "href": "/invoices/inv-1",
      "context": "Kund AB",
      "number": None,
      "amount": Decimal(1250),
      "currency": "SEK",
      "late": False,
      "updated_at": "2026-10-14T08:00:00Z",
    }

  @pytest.mark.parametrize(("dated", "late"), [("2026-10-13", True), (TODAY, False), ("2026-11-01", False), (None, False)])
  def test_a_numbered_draft_is_unsent_and_late_once_its_date_has_passed(self, dated: str | None, late: bool) -> None:
    unsent = invoice_resume_item(invoice_row(invoice_number="F-101", invoice_date=dated), TODAY)
    assert (unsent["kind"], unsent["number"], unsent["late"]) == ("invoice_unsent", "F-101", late)


class TestQuote:
  def test_an_open_quote_never_sent_is_to_be_sent_and_not_late(self) -> None:
    unsent = quote()
    assert (unsent["kind"], unsent["number"], unsent["late"], unsent["href"]) == ("quote_unsent", "OF-002", False, "/invoices/q-1")

  @pytest.mark.parametrize(
    "more",
    [
      {},
      # An accepted quote does not expire.
      {"valid_until": "2026-10-01"},
      {"status": "sent"},
      # Invoiced in part (crm#1196), or its follow-up cancelled.
      {"conversions": [{"status": "sent", "subtotal": 2000}]},
      {"conversions": [{"status": "cancelled", "subtotal": 4000}], "orders": [{"status": "cancelled"}]},
    ],
  )
  def test_an_accepted_quote_is_to_be_invoiced_and_never_late(self, more: Row) -> None:
    accepted = quote(quote_status="accepted", **more)
    assert (accepted["kind"], accepted["late"]) == ("quote_to_invoice", False)

  @pytest.mark.parametrize(
    "more",
    [
      {"status": "sent"},
      {"valid_until": "2026-10-13"},
      {"quote_status": "declined"},
      {"status": "cancelled"},
      {"status": "cancelled", "quote_status": "accepted"},
      {"quote_status": "accepted", "conversions": [{"status": "draft", "subtotal": 4000}]},
      {"quote_status": "accepted", "conversions": [{"status": "sent", "subtotal": 2000}, {"status": "draft", "subtotal": 2000}]},
      {"quote_status": "accepted", "orders": [{"status": "confirmed"}]},
    ],
  )
  def test_a_quote_the_user_has_nothing_to_do_with_is_left_out(self, more: Row) -> None:
    assert quote(**more) is None


@pytest.mark.asyncio
class TestList:
  async def found(self, work: Work) -> list[Any]:
    return await list_resume_items(work.session, work.company_id, NOW)

  async def faktura(self, work: Work, customer: str, number: str | None, touched: str = "2026-10-02T08:00:00Z", total: Any = 1250, **columns: Any) -> str:
    row = {"document_type": "invoice", "status": "draft", "invoice_date": TODAY, "updated_at": touched}
    return await work.invoice(customer, number, total, **{**row, **columns})  # type: ignore[arg-type]

  async def offert(self, work: Work, customer: str, number: str, touched: str, **columns: Any) -> str:
    row = {"document_type": "quote", "quote_status": "accepted", "valid_until": "2026-10-22", "due_date": "2026-10-22"}
    return await self.faktura(work, customer, number, touched, 4000, **{**row, **columns})

  async def test_fakturor_and_quotes_apart_never_a_quote_as_an_unsent_invoice(self, work: Work) -> None:
    customer = await work.customer("Kund AB")
    late = await self.faktura(work, customer, "F-090", invoice_date="2026-10-01")
    await self.offert(work, customer, "OF-002", "2026-10-14T09:03:00Z")
    await self.offert(work, customer, "OF-003", "2026-10-14T09:02:00Z", status="sent")
    invoiced = await self.offert(work, customer, "OF-009", "2026-10-14T09:05:00Z")
    await self.faktura(work, customer, "F-091", status="sent", converted_from_id=invoiced, total=4000)
    ordered = await self.offert(work, customer, "OF-010", "2026-10-14T09:06:00Z")
    await work.insert("sales_orders", customer_id=customer, source_invoice_id=ordered, status="confirmed")
    # The customer decides, or has said no.
    await self.offert(work, customer, "OF-011", "2026-10-14T09:07:00Z", status="sent", quote_status="open")
    await self.offert(work, customer, "OF-012", "2026-10-14T09:08:00Z", quote_status="declined")
    found = await self.found(work)
    assert [(row["kind"], row["number"], row["late"]) for row in found] == [
      ("invoice_unsent", "F-090", True),
      ("quote_to_invoice", "OF-002", False),
      ("quote_to_invoice", "OF-003", False),
    ]
    assert (found[0]["ref"], found[0]["context"], found[0]["amount"]) == (f"invoice:{late}", "Kund AB", Decimal(1250))

  async def test_an_untouched_accepted_quote_is_found_behind_invoiced_ones(self, work: Work) -> None:
    customer = await work.customer()
    await self.offert(work, customer, "OF-001", "2026-10-01T08:00:00Z")
    for number in range(2, RESUME_QUOTE_SCAN + 1):
      invoiced = await self.offert(work, customer, f"OF-{number:03d}", "2026-10-02T08:00:00Z")
      await self.faktura(work, customer, f"F-{number}", status="sent", converted_from_id=invoiced, total=4000)
    assert [row["number"] for row in await self.found(work)] == ["OF-001"]
    await self.offert(work, customer, "OF-100", "2026-10-03T08:00:00Z")
    assert [row["number"] for row in await self.found(work)] == ["OF-100"]

  async def test_only_draft_fakturor_with_an_issue_step_of_the_company(self, work: Work) -> None:
    customer = await work.customer()
    draft = await self.faktura(work, customer, None)
    # No door sends a negative invoice that credits nothing, and a sent one past its due date belongs to Att göra (crm#1084).
    await self.faktura(work, customer, "F-1", total=-100)
    for status in ("sent", "overdue", "partially_paid"):
      await self.faktura(work, customer, f"F-{status}", status=status, due_date="2026-09-01")
    await self.faktura(work, customer, "P-1", document_type="proforma")
    await self.faktura(work, customer, "F-2", company_id=OTHER)
    assert refs(await self.found(work)) == [f"invoice:{draft}"]

  async def test_the_drafts_of_the_books_and_the_runs_not_yet_booked(self, work: Work) -> None:
    async def run(month: int, status: str, touched: str) -> str:
      return await work.insert("salary_runs", period_year=2026, period_month=month, payment_date="2026-10-25", status=status, updated_at=touched)

    entry = await work.verifikat("2026-05-01", status="draft", description="Hyra oktober", updated_at="2026-10-13T08:00:00Z")
    await work.verifikat("2026-05-02", description="Bokfört", updated_at="2026-10-14T08:00:00Z")
    current = await run(10, "draft", "2026-10-12T08:00:00Z")
    stale = await run(8, "paid", "2026-09-01T08:00:00Z")
    await run(7, "booked", "2026-10-14T08:00:00Z")
    await run(6, "corrected", "2026-10-14T08:00:00Z")
    salary = {"kind": "salary_run"}
    assert await self.found(work) == [
      {**salary, "ref": f"salary:{stale}", "href": f"/salary/runs/{stale}", "context": "2026-08", "salaryStatus": "paid", "late": True}
      | {"updated_at": "2026-09-01T08:00:00+00:00"},
      {"kind": "journal_draft", "ref": f"journal:{entry}", "href": f"/bookkeeping/{entry}", "context": "Hyra oktober"}
      | {"updated_at": "2026-10-13T08:00:00+00:00"},
      {**salary, "ref": f"salary:{current}", "href": f"/salary/runs/{current}", "context": "2026-10", "salaryStatus": "draft", "late": False}
      | {"updated_at": "2026-10-12T08:00:00+00:00"},
    ]

  async def test_a_read_that_fails_is_empty_and_leaves_the_others(self, work: Work) -> None:
    entry = await work.verifikat("2026-05-01", status="draft")
    await self.faktura(work, await work.customer(), None)
    async with work.unreadable("FROM invoices"):
      assert refs(await self.found(work)) == [f"journal:{entry}"]
    async with work.unreadable("company_id"):
      assert await self.found(work) == []
    assert (await work.session.execute(text("SELECT 1"))).scalar() == 1
