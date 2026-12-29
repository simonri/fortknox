"""The ingående balanser a year's SIE file stated (port of src/lib/import/opening-balance/__tests__/sie-file.test.ts, 12
cases)."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.period_service import PeriodServiceError
from api.sie import service as sie
from api.sie.opening_balance.sie_file import SIEFileOpeningBalance, to_sie_file_opening_balance
from api.tests.reports.conftest import Books, books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

__all__ = ["books"]  # The company with its 2026.


def balance(account: Any, amount: Any, year: int = 0) -> dict[str, Any]:
  return {"account": account, "amount": amount, "yearIndex": year}


def manifest(balances: list[dict[str, Any]], **targets: str) -> dict[str, Any]:
  """The shape a continuation import seals: the file's #IB in source accounts plus the approved mappings (crm#1099). `targets`:
  a source account's own target, by `a<number>`."""
  accounts = dict.fromkeys(str(b["account"]) for b in balances)
  mappings = [{"sourceAccount": account, "targetAccount": targets.get(f"a{account}", account), "confidence": 1, "matchType": "exact"} for account in accounts]
  return {"prior_activity": True, "effectiveOpeningBalances": balances, "input": {"mappings": mappings}}


STATED = manifest([balance("1930", 12500.5), balance("1330", 100000), balance("2099", -112500.5)])


def of(stored: Any, filename: str | None = "f.se") -> SIEFileOpeningBalance | None:
  return to_sie_file_opening_balance({"id": "import-1", "filename": filename, "manifest": stored})


def lines(file: SIEFileOpeningBalance | None) -> list[tuple[str, Decimal, Decimal]]:
  assert file is not None
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in file["lines"]]


class TestToSIEFileOpeningBalance:
  def test_turns_the_stored_ib_into_debit_and_credit_lines_sorted_by_account(self) -> None:
    assert of(STATED, "2019.SE") == {
      "import_id": "import-1",
      "filename": "2019.SE",
      "lines": [
        {"account_number": "1330", "debit_amount": 100000, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 12500.5, "credit_amount": 0},
        {"account_number": "2099", "debit_amount": 0, "credit_amount": 112500.5},
      ],
      "total_debit": 112500.5,
      "total_credit": 112500.5,
    }

  def test_maps_through_the_approved_mappings_sums_accounts_that_share_a_target_and_skips_unmapped_ones(self) -> None:
    balances = [balance("1911", 100.1), balance("1912", 0.2), balance("0099", 50), balance("2081", -100.3)]
    file = of(manifest(balances, a1911="1930", a1912="1930", a0099=""))
    assert lines(file) == [("1930", Decimal("100.3"), 0), ("2081", 0, Decimal("100.3"))]
    assert file and file["total_debit"] == file["total_credit"]

  def test_reports_an_unbalanced_statement_as_it_is_for_the_caller_to_refuse(self) -> None:
    file = of(manifest([balance("2641", 75), balance("1930", 100)]))
    assert file and (file["total_debit"], file["total_credit"]) == (175, 0)

  def test_ignores_other_years_zero_sums_and_malformed_rows(self) -> None:
    rows = [balance("1930", 10, -1), balance("1930", 5), balance("1930", -5), balance(1510, 7), balance("1510", "x")]
    assert of(manifest(rows), None) is None

  def test_is_none_for_a_manifest_without_a_stored_ib(self) -> None:
    assert of({"input": {"mappings": []}}) is None
    assert of(None) is None


@pytest.mark.asyncio
class TestReadSIEFileOpeningBalance:
  async def stored(self, books: Books, day: int, **columns: Any) -> str:
    row = {
      "filename": "2019.SE",
      "file_hash": uuid4().hex,
      "sie_type": 4,
      "status": "completed",
      "fiscal_period_id": books.period_id,
      "job_kind": "import",
      "job_state": "completed",
      "job_phase": "finalize",
      "created_at": f"2026-03-{day:02}T12:00:00+00:00",
      "manifest": STATED,
      **columns,
    }
    return await books.insert("sie_imports", **row)

  async def test_reads_the_latest_completed_import_of_the_year_within_the_company(self, books: Books) -> None:
    await self.stored(books, 1)
    latest = await self.stored(books, 2, filename="igen.SE")
    await self.stored(books, 3, job_state="undone")
    await self.stored(books, 4, job_kind="duplicate_repair")
    await self.stored(books, 5, fiscal_period_id=None)
    await self.stored(books, 6, company_id=uuid4())
    file = await sie.read_sie_file_opening_balance(books.session, books.company_id, str(books.period_id))
    assert file and (file["import_id"], file["filename"], len(file["lines"])) == (latest, "igen.SE", 3)

  async def test_is_none_when_the_year_has_no_completed_import(self, books: Books) -> None:
    assert await sie.read_sie_file_opening_balance(books.session, books.company_id, str(books.period_id)) is None

  async def test_raises_a_read_error_instead_of_hiding_it(self, books: Books) -> None:
    with pytest.raises(DBAPIError, match="invalid input syntax for type uuid"):
      await sie.read_sie_file_opening_balance(books.session, books.company_id, "period-1")


@pytest.mark.asyncio
class TestPreviousYearHasBookkeeping:
  """PH 193: asked of 2027, whose year before is the books' 2026."""

  LINES = (("1930", 100, 0), ("3001", 0, 100))

  async def asked(self, books: Books, period_start: str = "2027-01-01", company_id: UUID | None = None) -> bool:
    return await sie.previous_year_has_bookkeeping(books.session, company_id or books.company_id, period_start)

  async def test_is_true_when_the_year_before_holds_a_posted_verifikat_that_is_not_a_storno(self, books: Books) -> None:
    """Imported again."""
    await books.verifikat("2026-06-01", *self.LINES)
    assert await self.asked(books) is True
    assert await self.asked(books, company_id=uuid4()) is False

  async def test_is_false_when_the_undone_year_has_only_reversed_originals_and_stornos_left(self, books: Books) -> None:
    """crm#1099."""
    await books.verifikat("2026-06-01", *self.LINES, status="reversed", source_type="import")
    await books.verifikat("2026-06-01", *self.LINES, source_type="storno")
    assert await self.asked(books) is False

  async def test_is_false_for_the_first_year_of_the_company(self, books: Books) -> None:
    await books.verifikat("2026-06-01", *self.LINES)
    assert await self.asked(books, "2026-01-01") is False

  async def test_raises_a_read_error_instead_of_answering_false(self, books: Books) -> None:
    await books.verifikat("2026-06-01", *self.LINES)
    for table, error in (("journal_entries", DBAPIError), ("fiscal_periods", PeriodServiceError)):
      savepoint = await books.session.begin_nested()
      await books.session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))
      with pytest.raises(error, match=f'relation "{table}" does not exist'):
        await self.asked(books)
      await savepoint.rollback()
