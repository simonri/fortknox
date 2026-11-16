"""lib/bookkeeping/__tests__/reminder-fee-entries.test.ts: the påminnelseavgift verifikat (debit 1510, credit 3990),
with the engine's findFiscalPeriod / createJournalEntry replaced as the TS mocked them (the `captured` fixture)."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.reminder_fee_entries import create_reminder_fee_entry
from api.tests.bookkeeping.invoice_fakes import Captured, by_account

pytestmark = pytest.mark.asyncio

BASE: dict[str, Any] = {
  "invoiceId": "inv-1",
  "invoiceNumber": "F2026001",
  "companyId": "company-1",
  "userId": "user-1",
  "feeAmount": 60,
  "asOfDate": "2026-05-26",
}


async def test_books_a_balanced_entry_debit_1510_credit_3990(captured: Captured) -> None:
  result = await create_reminder_fee_entry(None, BASE)  # type: ignore[arg-type]
  assert result == {"journal_entry_id": "entry-1"}
  assert len(captured.inputs) == 1
  input_ = captured.input
  assert input_["source_type"] == "reminder_fee"
  assert input_["source_id"] == "inv-1"
  assert input_["fiscal_period_id"] == "period-1"
  assert input_["entry_date"] == "2026-05-26"
  assert input_["description"] == "Påminnelseavgift faktura F2026001"
  assert len(input_["lines"]) == 2
  [debit] = by_account(input_, "1510")
  [credit] = by_account(input_, "3990")
  assert debit["debit_amount"] == 60
  assert debit["credit_amount"] == 0
  assert credit["debit_amount"] == 0
  assert credit["credit_amount"] == 60


async def test_rounds_the_fee_to_2_decimals(captured: Captured) -> None:
  await create_reminder_fee_entry(None, {**BASE, "feeAmount": 59.999})  # type: ignore[arg-type]
  [debit] = by_account(captured.input, "1510")
  [credit] = by_account(captured.input, "3990")
  assert debit["debit_amount"] == Decimal(60)
  assert credit["credit_amount"] == Decimal(60)


async def test_returns_none_and_does_not_call_the_engine_when_fee_amount_is_0(captured: Captured) -> None:
  assert await create_reminder_fee_entry(None, {**BASE, "feeAmount": 0}) is None  # type: ignore[arg-type]
  assert captured.inputs == []


async def test_returns_none_and_does_not_call_the_engine_when_fee_amount_is_negative(captured: Captured) -> None:
  assert await create_reminder_fee_entry(None, {**BASE, "feeAmount": -1}) is None  # type: ignore[arg-type]
  assert captured.inputs == []


async def test_returns_none_when_no_open_fiscal_period_is_found(captured: Captured) -> None:
  captured.period = None
  assert await create_reminder_fee_entry(None, BASE) is None  # type: ignore[arg-type]
  assert captured.inputs == []


# The reminded invoice's dimensions: both legs carry its default_dimensions, as the invoice payment does.


async def test_stamps_a_tagged_invoice_bag_on_both_legs_one_copy_per_line(captured: Captured) -> None:
  await create_reminder_fee_entry(None, {**BASE, "invoiceDefaultDimensions": {"6": "P001", "1": "KS01"}})  # type: ignore[arg-type]
  [debit] = by_account(captured.input, "1510")
  [credit] = by_account(captured.input, "3990")
  assert debit["dimensions"] == {"1": "KS01", "6": "P001"}
  assert credit["dimensions"] == {"1": "KS01", "6": "P001"}
  assert debit["dimensions"] is not credit["dimensions"]


@pytest.mark.parametrize("bag", ["missing", None, {}])
async def test_leaves_the_fee_of_an_untagged_invoice_untagged(captured: Captured, bag: Any) -> None:
  input_ = dict(BASE) if bag == "missing" else {**BASE, "invoiceDefaultDimensions": bag}
  await create_reminder_fee_entry(None, input_)  # type: ignore[arg-type]
  for line in captured.input["lines"]:
    assert "dimensions" not in line
