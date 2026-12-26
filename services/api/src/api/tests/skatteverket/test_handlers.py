"""Port of src/lib/skatteverket/handlers/__tests__/tax-row-follows-correction.test.ts, plus the consumer run by a real rättelse."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping.storno_service import correct_entry
from api.events.types import JournalEntryCorrected
from api.skatteverket import handlers
from api.skatteverket.handlers import move_tax_account_rows_on_correction
from api.tests.banking.conftest import refuse
from api.tests.banking.ingest_world import failing_statement
from api.tests.events.conftest import capture_log
from api.tests.skatteverket.matching import Matching
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, book

pytestmark = pytest.mark.asyncio

CHARGE = (("2510", 1000, 0), ("1630", 0, 1000))
STORNO = (("1630", 1000, 0), ("2510", 0, 1000))


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Any:
  return capture_log(monkeypatch, handlers)


async def corrected(matching: Matching, *, reversed_: bool = True) -> tuple[str, JournalEntryCorrected]:
  """A row linked to a verifikat that a rättelse replaced; answers the row id and the event."""
  original = await matching.entry("original", *CHARGE, on="2026-04-04")
  row = await matching.row("row", -1000, "Debiterad preliminärskatt", on="2026-04-04", linked_to="original")
  if reversed_:
    await matching.reverse("original", *STORNO, on="2026-04-04")
  replacement = await matching.entry("corrected", ("2518", 1000, 0), ("1630", 0, 1000), on="2026-04-04")
  payload = JournalEntryCorrected(
    original={"id": original}, storno={"id": str(uuid4())}, corrected={"id": replacement}, user_id="user-1", company_id=str(matching.company_id)
  )
  return row.id, payload


async def linked(matching: Matching, row_id: str) -> str:
  entry_id = await matching.books.linked(row_id)
  assert entry_id is not None
  return matching.names[entry_id]


async def test_moves_the_rows_of_the_reversed_original_to_the_corrected_verifikat_company_scoped(matching: Matching, log: Any) -> None:
  row_id, payload = await corrected(matching)
  await matching.entry("bystander", *CHARGE, on="2026-04-05")
  other = await matching.row("other", -1000, on="2026-04-05", linked_to="bystander")
  await move_tax_account_rows_on_correction(payload.model_copy(update={"company_id": str(uuid4())}), matching.session)
  assert await linked(matching, row_id) == "original"
  await move_tax_account_rows_on_correction(payload, matching.session)
  assert (await linked(matching, row_id), await linked(matching, other.id)) == ("corrected", "bystander")
  assert log.records == []


async def test_leaves_the_rows_when_the_original_still_stands(matching: Matching) -> None:
  """A storno moved out of a locked year leaves the original posted."""
  row_id, payload = await corrected(matching, reversed_=False)
  await move_tax_account_rows_on_correction(payload, matching.session)
  assert await linked(matching, row_id) == "original"


async def test_moves_nothing_when_the_original_cannot_be_read(matching: Matching, log: Any) -> None:
  row_id, payload = await corrected(matching)
  async with failing_statement(matching.session, "SELECT status FROM journal_entries", "down"):
    await move_tax_account_rows_on_correction(payload, matching.session)
  assert await linked(matching, row_id) == "original"
  assert [record["msg"] for record in log.records] == ["could not read the corrected verifikat"]


async def test_does_not_raise_when_the_move_fails_or_there_is_no_database(matching: Matching, log: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  row_id, payload = await corrected(matching)
  async with refuse(matching.session, "skattekonto_transactions", "UPDATE", "permission denied", "42501"):
    await move_tax_account_rows_on_correction(payload, matching.session)
  assert await linked(matching, row_id) == "original"

  def unavailable() -> Any:
    raise RuntimeError("no database")

  monkeypatch.setattr("api.worker.AsyncSessionMaker", unavailable)
  await move_tax_account_rows_on_correction(payload, None)
  assert [record["msg"] for record in log.records] == [
    "could not move tax account rows to the corrected verifikat",
    "tax account rows did not follow the correction",
  ]


async def test_a_real_rattelse_takes_the_booked_row_along(books: SkattekontoBooks) -> None:
  row_id = await books.row(-1000, "Debiterad preliminärskatt")
  [booked] = await book(books, row_id)
  assert booked["ok"], booked
  original = await books.linked(row_id)
  assert original is not None
  lines = [
    {"account_number": "2510", "debit_amount": Decimal(1000), "credit_amount": Decimal(0)},
    {"account_number": "1630", "debit_amount": Decimal(0), "credit_amount": Decimal(1000)},
  ]
  result = await correct_entry(books.session, books.seeded.company_id, books.seeded.user_id, original, lines)
  assert await books.linked(row_id) == str(result["corrected"]["id"]) != original
