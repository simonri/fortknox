"""Port of src/lib/reports/__tests__/journal-register.test.ts, on real verifikat."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import journal_register_rpc
from api.common.db_error import DatabaseError
from api.reports.journal_register import generate_journal_register, generate_journal_register_page
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

YEAR = {"start": "2026-01-01", "end": "2026-12-31"}
ORE = Decimal("33.33")


async def register(books: Books) -> dict[str, Any]:
  return await generate_journal_register(books.session, books.company_id, str(books.period_id))


async def register_page(books: Books, **options: Any) -> dict[str, Any]:
  return await generate_journal_register_page(books.session, books.company_id, books.period_id, **options)


class TestJournalRegister:
  async def test_an_empty_report_without_a_period(self, books: Books) -> None:
    report = await generate_journal_register(books.session, books.company_id, str(uuid4()))
    assert report == {"entries": [], "total_entries": 0, "total_debit": 0, "total_credit": 0, "period": {"start": "", "end": ""}}

  async def test_an_empty_report_without_verifikat(self, books: Books) -> None:
    assert await register(books) == {"entries": [], "total_entries": 0, "total_debit": 0, "total_credit": 0, "period": YEAR}

  async def test_a_verifikat_of_more_lines_than_a_read_holds_is_listed_once(self, books: Books) -> None:
    """#790/#793: Accounted's page boundary served a line twice."""
    await books.verifikat("2026-01-02", *[("1930", 1, 0)] * 1100)
    await books.verifikat("2026-01-15", ("5010", 4000, 0))
    filler, rent = (await register(books))["entries"]
    assert (filler["total_debit"], len(filler["lines"])) == (1100, 1100)
    assert (rent["total_debit"], len(rent["lines"])) == (4000, 1)

  async def test_lists_the_verifikat_in_registration_order_with_their_totals(self, books: Books) -> None:
    await books.verifikat("2026-01-20", ("1930", 500, 0), ("3001", 0, 500), voucher_number=2)
    await books.verifikat("2026-01-25", ("5010", 200, 0), ("1930", 0, 200), voucher_series="B", voucher_number=1)
    await books.verifikat("2026-01-30", ("3001", 0, 1000), ("1510", 1000, 0), voucher_number=1)
    report = await register(books)
    assert [(e["voucher_series"], e["voucher_number"], e["total_debit"], e["total_credit"]) for e in report["entries"]] == [
      ("A", 1, 1000, 1000),
      ("A", 2, 500, 500),
      ("B", 1, 200, 200),
    ]
    assert [line["account_number"] for line in report["entries"][0]["lines"]] == ["1510", "3001"]
    assert (report["total_entries"], report["total_debit"], report["total_credit"]) == (3, 1700, 1700)

  async def test_includes_reversed_verifikat_and_no_drafts(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1930", 100, 0), ("3001", 0, 100), status="reversed")
    await books.verifikat("2026-01-16", ("1930", 7, 0), status="draft", voucher_number=0)
    assert [e["status"] for e in (await register(books))["entries"]] == ["reversed"]

  async def test_includes_the_opening_balance_entry(self, books: Books) -> None:
    opening = await books.verifikat("2026-01-01", ("1930", 100, 0), ("2010", 0, 100), source_type="opening_balance")
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": books.period_id})
    assert [e["source_type"] for e in (await register(books))["entries"]] == ["opening_balance"]

  async def test_names_accounts_from_the_chart(self, books: Books) -> None:
    await books.accounts(k1930="Företagskonto")
    await books.verifikat("2026-01-15", ("1930", 100, 0), ("9999", 0, 100))
    [entry] = (await register(books))["entries"]
    assert [line["account_name"] for line in entry["lines"]] == ["Företagskonto", "Konto 9999"]

  async def test_a_verifikat_without_a_series_counts_as_a(self, books: Books) -> None:
    await books.verifikat("2026-01-15", ("1930", 100, 0), ("3001", 0, 100), voucher_series="")
    [entry] = (await register(books))["entries"]
    assert entry["voucher_series"] == "A"
    assert (await register_page(books))["entries"] == [entry]


class TestJournalRegisterPage:
  @staticmethod
  async def book(books: Books) -> str:
    """Three verifikat; the second one's id."""
    await books.accounts(k1930="Företagskonto")
    await books.verifikat("2026-03-01", ("1930", 100, 0), ("3001", 0, 100), description="Ver 1")
    second = await books.verifikat("2026-03-01", ("5010", ORE, 0), ("1930", 0, ORE), description="Ver 2", status="reversed")
    await books.verifikat("2026-03-01", ("1930", 1, 0), ("3001", 0, 1), description="Ver 3")
    return second

  async def test_a_page_in_registration_order_with_the_totals_and_a_cursor(self, books: Books) -> None:
    second = await self.book(books)
    page = await register_page(books, limit=2)
    assert page["entries"] == (await register(books))["entries"][:2]
    assert page["entries"][1] == {
      "voucher_series": "A",
      "voucher_number": 2,
      "date": "2026-03-01",
      "description": "Ver 2",
      "source_type": "manual",
      "status": "reversed",
      "lines": [
        {"account_number": "1930", "account_name": "Företagskonto", "debit": 0, "credit": ORE},
        {"account_number": "5010", "account_name": "Konto 5010", "debit": ORE, "credit": 0},
      ],
      "total_debit": ORE,
      "total_credit": ORE,
    }
    assert page["next"] == {"voucher_series": "A", "voucher_number": 2, "id": second}
    assert page["totals"] == {"total_entries": 3, "total_debit": Decimal("134.33"), "total_credit": Decimal("134.33"), "period": YEAR}

  async def test_continues_after_a_cursor_without_totals_and_ends_on_a_short_page(self, books: Books) -> None:
    second = await self.book(books)
    page = await register_page(books, after={"voucher_series": "A", "voucher_number": 2, "id": second}, limit=2)
    assert [e["voucher_number"] for e in page["entries"]] == [3]
    assert page["next"] is None
    assert "totals" not in page

  async def test_a_page_that_ends_the_period_exactly_has_no_cursor(self, books: Books) -> None:
    await self.book(books)
    assert (await register_page(books, limit=3))["next"] is None

  async def test_an_unknown_period_has_no_verifikat(self, books: Books) -> None:
    page = await generate_journal_register_page(books.session, books.company_id, uuid4())
    totals = {"total_entries": 0, "total_debit": 0, "total_credit": 0, "period": {"start": "", "end": ""}}
    assert page == {"entries": [], "next": None, "totals": totals}

  @pytest.mark.parametrize(("query", "context"), [("_PAGE", "get_journal_register_page"), ("_COUNT", "get_journal_register_totals")])
  async def test_a_failed_read_is_a_database_error(self, books: Books, monkeypatch: pytest.MonkeyPatch, query: str, context: str) -> None:
    monkeypatch.setattr(journal_register_rpc, query, text("SELECT 1 / 0"))
    with pytest.raises(DatabaseError, match=context):
      await register_page(books)
