"""Port of src/lib/reports/__tests__/invoice-register-coverage.test.ts (14 of 15 cases; invoicing.delta.15).

The TS answered the RPC get_invoice_register_coverage from in-memory tables (tests/reskontra-rpc-port.ts); the RPC is
Python here, so the invoices, lines and verifikat are rows of the company and a failed read is a statement the database
refuses. Not ported: 'reads a null boundary as unknown' (the answer of the SQL function before 20261110100000, which
Fortknox never had). The arguments the TS read back from the RPC call are asserted as the rows they let through.
"""

import re
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.reports.invoice_register_coverage import (
  AR_ACCOUNTS,
  INVOICE_ENGINE_SOURCE_TYPES,
  NO_INVOICE_REGISTER_COVERAGE,
  fetch_invoice_register_coverage,
  has_pre_register_ar_in_period,
)
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.invoicing.conftest import company, insert_invoice  # noqa: F401
from api.tests.ledger.conftest import insert_period
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-09"


class Books:
  def __init__(self, session: AsyncSession, company_id: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company_id, user
    self.periods: dict[int, UUID] = {}
    self.voucher = 0

  async def period(self, year: int = 2026) -> UUID:
    if year not in self.periods:
      self.periods[year] = await insert_period(self.session, self.company, self.user.id, start=date(year, 1, 1), end=date(year, 12, 31))
    return self.periods[year]

  async def invoice(self, invoice_date: str, *, status: str = "sent", with_line: bool = False, **columns: Any) -> None:
    """An invoice of the register: sent, unlinked and without lines unless told."""
    invoice_id = await insert_invoice(
      self.session, self.company, self.user.id, status=status, invoice_number=uuid4().hex[:8], invoice_date=date.fromisoformat(invoice_date), **columns
    )
    if with_line:
      await self.session.execute(
        text("""
          INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total)
          VALUES (:i, 0, 'Konsulttid', 1, 'st', 10000, 10000)
        """),
        {"i": invoice_id},
      )

  async def verifikat(self, entry_date: str, *, source_type: str = "manual", account: str = "1510", credit: bool = False) -> UUID:
    """A posted verifikat debiting `account`."""
    day = date.fromisoformat(entry_date)
    lines = (
      (Line("1930", debit_amount=1250), Line(account, credit_amount=1250)) if credit else (Line(account, debit_amount=1250), Line("3001", credit_amount=1250))
    )
    self.voucher += 1
    seeded = Seeded(self.user.id, self.company, await self.period(day.year))
    return await insert_posted_journal_entry(self.session, seeded, voucher_number=self.voucher, entry_date=day, source_type=source_type, lines=lines)


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:  # noqa: F811
  return Books(session, company, user)


def refuse(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, pattern: str) -> None:
  original = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if re.search(pattern, str(statement)):
      raise DBAPIError(str(statement), None, Exception("statement timeout"))
    return await original(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def coverage(books: Books) -> dict[str, Any]:
  return dict(await fetch_invoice_register_coverage(books.session, books.company, today=TODAY))


@pytest.mark.asyncio
class TestFetchInvoiceRegisterCoverage:
  async def test_discloses_everything_before_today_when_the_register_is_empty_and_the_books_carry_ar_debits(self, books: Books) -> None:
    await books.invoice("2026-01-01", status="draft")
    await books.invoice("2026-01-01", document_type="proforma")
    await books.verifikat("2025-12-01", source_type="import")
    assert await coverage(books) == {"covers_from": TODAY, "has_pre_register_invoices": True}

  async def test_reads_an_empty_register_with_no_ar_debits_in_the_books_as_nothing_to_disclose(self, books: Books) -> None:
    await books.verifikat("2026-07-01", credit=True)
    assert await coverage(books) == {"covers_from": TODAY, "has_pre_register_invoices": False}

  @pytest.mark.parametrize("account", ["1510", "1513"])
  async def test_flags_pre_register_invoices_when_a_posted_non_engine_ar_debit_predates_the_first_invoice(self, books: Books, account: str) -> None:
    assert AR_ACCOUNTS == ("1510", "1513")
    await books.invoice("2026-07-19")
    await books.verifikat("2026-07-01", account=account)
    assert await coverage(books) == {"covers_from": "2026-07-19", "has_pre_register_invoices": True}

  async def test_reads_an_ar_credit_an_engine_verifikat_and_an_entry_on_the_boundary_as_no_evidence(self, books: Books) -> None:
    await books.invoice("2026-07-19")
    await books.verifikat("2026-07-01", credit=True)
    await books.verifikat("2026-07-02", source_type="storno")
    await books.verifikat("2026-07-19")
    assert await coverage(books) == {"covers_from": "2026-07-19", "has_pre_register_invoices": False}

  @pytest.mark.parametrize("refused", ["FROM invoices", "FROM journal_entries"])
  async def test_degrades_to_unknown_when_the_read_errors_never_to_a_confident_complete(
    self, books: Books, monkeypatch: pytest.MonkeyPatch, refused: str
  ) -> None:
    await books.invoice("2026-07-19")
    refuse(monkeypatch, books.session, refused)
    assert await coverage(books) == NO_INVOICE_REGISTER_COVERAGE


@pytest.mark.asyncio
class TestInvoicesRegisteredFromTheBooks:
  """A registration (linked to the verifikat that booked it, no lines) is an open item of an older reskontra; it must
  not pull the boundary back over that period."""

  async def test_starts_the_boundary_at_the_first_invoice_the_register_holds_the_whole_history_of(self, books: Books) -> None:
    imported = await books.verifikat("2025-11-15", source_type="import")
    await books.invoice("2025-11-15", journal_entry_id=imported)
    await books.invoice("2026-10-01", journal_entry_id=await books.verifikat("2026-10-01", source_type="invoice_created"), with_line=True)
    assert await coverage(books) == {"covers_from": "2026-10-01", "has_pre_register_invoices": True}

  async def test_takes_an_unlinked_invoice_as_complete_history_too(self, books: Books) -> None:
    await books.invoice("2025-11-15", journal_entry_id=await books.verifikat("2025-11-15", source_type="import"))
    await books.invoice("2026-02-01")
    await books.invoice("2026-03-01", journal_entry_id=await books.verifikat("2026-03-01", source_type="invoice_created"), with_line=True)
    assert (await coverage(books))["covers_from"] == "2026-02-01"

  async def test_discloses_everything_before_today_when_the_register_holds_only_registrations(self, books: Books) -> None:
    await books.invoice("2025-11-15", journal_entry_id=await books.verifikat("2025-11-15", source_type="import"))
    assert await coverage(books) == {"covers_from": TODAY, "has_pre_register_invoices": True}

  async def test_keeps_a_first_invoice_with_lines_as_the_boundary_linked_or_not(self, books: Books) -> None:
    await books.verifikat("2026-07-01")
    await books.invoice("2026-07-19", journal_entry_id=await books.verifikat("2026-07-19", source_type="invoice_created"), with_line=True)
    assert await coverage(books) == {"covers_from": "2026-07-19", "has_pre_register_invoices": True}


@pytest.mark.asyncio
class TestHasPreRegisterArInPeriod:
  async def test_requires_pre_register_ar_activity_inside_the_given_period(self, books: Books) -> None:
    await books.invoice("2026-07-19")
    await books.verifikat("2025-07-01")
    assert await has_pre_register_ar_in_period(books.session, books.company, await books.period(2026)) is False

  async def test_is_true_when_flagged_activity_exists_inside_the_period(self, books: Books) -> None:
    await books.invoice("2026-07-19")
    await books.verifikat("2026-07-01")
    assert await has_pre_register_ar_in_period(books.session, books.company, await books.period(2026)) is True

  async def test_explains_an_empty_registers_reconciliation_difference_by_the_imported_ar_in_the_period(self, books: Books) -> None:
    await books.verifikat("2026-03-01", source_type="import")
    assert await has_pre_register_ar_in_period(books.session, books.company, await books.period(2026)) is True
    assert await has_pre_register_ar_in_period(books.session, books.company, await books.period(2025)) is False

  async def test_is_false_when_the_company_is_not_flagged_or_the_read_fails(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.invoice("2026-01-02")
    period = await books.period(2026)
    assert await has_pre_register_ar_in_period(books.session, books.company, period) is False
    await books.session.execute(text("UPDATE invoices SET invoice_date = '2026-07-19' WHERE company_id = :c"), {"c": books.company})
    await books.verifikat("2026-07-01")
    assert await has_pre_register_ar_in_period(books.session, books.company, period) is True
    refuse(monkeypatch, books.session, "FROM journal_entries")
    assert await has_pre_register_ar_in_period(books.session, books.company, period) is False


class TestInvoiceEngineSourceTypes:
  def test_covers_every_source_type_the_invoice_engine_writes(self) -> None:
    """Scans the ports of invoice-entries.ts, rot-rut-entries.ts and storno-service.ts instead of trusting the list."""
    root = Path(__file__).resolve().parents[2] / "bookkeeping"
    written: set[str] = set()
    for name in ("invoice_entries.py", "rot_rut_entries.py", "storno_service.py"):
      written.update(re.findall(r"\"source_type\": \"([a-z_]+)\"", (root / name).read_text()))
    assert written
    assert sorted(t for t in written if t not in INVOICE_ENGINE_SOURCE_TYPES) == []
