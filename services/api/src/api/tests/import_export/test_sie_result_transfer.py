"""Port of src/lib/import/__tests__/sie-result-transfer.test.ts (17 cases). A year imported on top of the year before opens
with last year's result on 2099, while the file's #IB has moved it to 2091 or 2098. The import books the year-end's omföring
when that move is all that differs, and nothing when anything else differs too. Booked on real books, where the TS mocked the
year-end's plan and post. All amounts are invented."""

import re
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, get_actor
from api.settings import settings
from api.sie import job_worker, result_transfer, service
from api.sie.continuity import OpeningBalanceDifference
from api.sie.result_transfer import FileResultTransfer, ResultAccounts, book_file_result_transfer, file_result_transfer, result_transfer_notice
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.import_export.sie_files import mapping
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

AB = ResultAccounts(result="2099", carry="2098", retained="2091")


def row(account: str, file: str, books: str) -> OpeningBalanceDifference:
  return {"account": account, "file": Decimal(file), "books": Decimal(books), "difference": Decimal(books) - Decimal(file)}


PROFIT_ON_2091 = [row("2091", "-48211.37", "0"), row("2099", "0", "-48211.37")]
"""The books carry a profit of 48 211,37 on 2099; the file has it on 2091."""
LOSS_ON_2098 = [row("2098", "1204.50", "0"), row("2099", "0", "1204.50")]
REVISED = [*PROFIT_ON_2091, row("1930", "5000", "4500")]


class TestFileResultTransfer:
  def test_reads_a_profit_the_file_carries_on_balanserat_resultat(self) -> None:
    assert file_result_transfer(PROFIT_ON_2091, AB) == FileResultTransfer("retained", "2091", Decimal("48211.37"))

  def test_reads_a_loss_the_file_carries_on_2098(self) -> None:
    assert file_result_transfer(LOSS_ON_2098, AB) == FileResultTransfer("carry", "2098", Decimal("-1204.50"))

  def test_reads_part_of_2099_moved_when_the_file_keeps_the_rest_there(self) -> None:
    """The file keeps this year's carry on 2099 and moves it by a voucher; the books carry an older year on top, which the
    file has on 2098."""
    partial = [row("2098", "2000", "-7000"), row("2099", "6000", "15000")]
    assert file_result_transfer(partial, AB) == FileResultTransfer("carry", "2098", Decimal(-9000))

  def test_reads_nothing_when_another_account_differs_too(self) -> None:
    """A revised closing is not an omföring."""
    assert file_result_transfer(REVISED, AB) is None

  def test_reads_nothing_when_the_two_amounts_do_not_cancel(self) -> None:
    assert file_result_transfer([PROFIT_ON_2091[0], row("2099", "0", "-205000")], AB) is None

  def test_reads_nothing_when_the_other_account_is_not_where_a_result_is_carried(self) -> None:
    assert file_result_transfer([row("2099", "0", "-1000"), row("2440", "-1000", "0")], AB) is None

  def test_reads_nothing_without_a_difference_on_the_result_account(self) -> None:
    assert file_result_transfer([row("2091", "-1000", "0"), row("2098", "0", "-1000")], AB) is None
    assert file_result_transfer([PROFIT_ON_2091[1]], AB) is None


class Books:
  """2025 closed with its result on 2099, and 2026 imported on top of it."""

  def __init__(self, session: AsyncSession, s: Seeded, earlier: UUID) -> None:
    self.session, self.s, self.earlier = session, s, earlier
    self.actor = CommitActor(type="user", user_id=s.user_id)

  async def result_of_2025(self, credit: str, debit: str = "0") -> None:
    lines = [Line("1930", Decimal(credit), Decimal(debit)), Line("2099", Decimal(debit), Decimal(credit))]
    await insert_posted_journal_entry(
      self.session, self.s, fiscal_period_id=self.earlier, voucher_number=1, entry_date=date(2025, 12, 31), source_type="import", lines=lines
    )

  async def moved(self, amount: str, to: str, *, number: int, source_type: str, series: str = "A") -> UUID:
    lines = [Line("2099", Decimal(amount), 0), Line(to, 0, Decimal(amount))]
    return await insert_posted_journal_entry(
      self.session, self.s, voucher_series=series, voucher_number=number, entry_date=date(2026, 1, 1), source_type=source_type, lines=lines
    )

  async def book(self, differences: list[OpeningBalanceDifference], *, submitted: bool = True) -> dict[str, Any] | None:
    return await book_file_result_transfer(
      self.session,
      company_id=self.s.company_id,
      fiscal_period_id=self.s.fiscal_period_id,
      user_id=self.s.user_id,
      actor=self.actor if submitted else None,
      differences=differences,
    )

  async def omforingar(self) -> list[tuple[Any, ...]]:
    found = await self.session.execute(
      text(
        """SELECT e.id::text, e.entry_date::text, e.status, e.committed_actor_type, l.account_number, l.debit_amount, l.credit_amount
             FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
            WHERE e.company_id = :c AND e.source_type = 'result_appropriation' ORDER BY l.sort_order, l.account_number DESC"""
      ),
      {"c": self.s.company_id},
    )
    return [tuple(line) for line in found]


async def books_of(session: AsyncSession, entity_type: str) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  await insert_accounts(session, company_id, user_id, "1930", "2091", "2098", "2099")
  earlier, year = [
    await insert_fiscal_period(session, user_id, company_id, period_start=date(y, 1, 1), period_end=date(y, 12, 31), name=str(y)) for y in (2025, 2026)
  ]
  return Books(session, Seeded(user_id, company_id, year), earlier)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return await books_of(session, "aktiebolag")


@pytest.mark.asyncio
class TestBookFileResultTransfer:
  MOVED = {"date": "2026-01-01", "from": "2099", "to": "2091", "amount": Decimal("48211.37")}

  async def test_books_the_year_ends_omforing_onto_the_files_account_for_the_submitter(self, books: Books) -> None:
    await books.result_of_2025("48211.37")
    transfer = await books.book(PROFIT_ON_2091)
    lines = await books.omforingar()
    assert transfer == {"entryId": lines[0][0], "voucher": "A1", **self.MOVED}
    amount, header = Decimal("48211.37"), (lines[0][0], "2026-01-01", "posted", "user")
    assert lines == [(*header, "2099", amount, 0), (*header, "2091", 0, amount)]
    assert get_actor() is None

  async def test_books_nothing_when_the_year_end_would_move_another_amount(self, books: Books) -> None:
    """The file's own voucher moved part of it."""
    await books.result_of_2025("48211.37")
    await books.moved("43195.33", "2098", number=1, source_type="import", series="B")
    with capture_logs() as logs:
      assert await books.book(PROFIT_ON_2091) is None
    assert logs == []
    assert await books.omforingar() == []

  async def test_books_nothing_when_the_year_end_has_nothing_to_move(self, books: Books) -> None:
    assert await books.book(PROFIT_ON_2091) is None
    assert await books.omforingar() == []

  async def test_names_the_omforing_the_year_already_has(self, books: Books) -> None:
    await books.result_of_2025("48211.37")
    entry_id = await books.moved("48211.37", "2091", number=7, source_type="result_appropriation")
    assert await books.book(PROFIT_ON_2091) == {"entryId": str(entry_id), "voucher": "A7", **self.MOVED}
    assert len(await books.omforingar()) == 2

  async def test_names_nothing_when_the_years_omforing_went_elsewhere(self, books: Books) -> None:
    """The close moved the result to 2098; the file has it on 2091."""
    await books.result_of_2025("48211.37")
    await books.moved("48211.37", "2098", number=7, source_type="result_appropriation")
    assert await books.book(PROFIT_ON_2091) is None
    assert len(await books.omforingar()) == 2

  async def test_reads_nothing_for_differences_that_are_not_the_omforing(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(result_transfer, "resolve_company_entity_type", None)
    with capture_logs() as logs:
      assert await books.book(REVISED) is None
    assert logs == []

  async def test_books_nothing_for_an_enskild_firma_which_closes_straight_into_2010(self, session: AsyncSession) -> None:
    books = await books_of(session, "enskild_firma")
    await books.result_of_2025("48211.37")
    with capture_logs() as logs:
      assert await books.book(PROFIT_ON_2091) is None
    assert logs == []
    assert await books.omforingar() == []

  async def test_posts_in_the_surrounding_scope_when_the_job_sealed_no_submitter(self, books: Books) -> None:
    await books.result_of_2025("0", debit="1204.50")
    transfer = await books.book(LOSS_ON_2098, submitted=False)
    assert transfer is not None
    assert (transfer["to"], transfer["amount"]) == ("2098", Decimal("1204.50"))
    loss = Decimal("1204.50")
    assert [line[3:] for line in await books.omforingar()] == [(None, "2098", loss, 0), (None, "2099", 0, loss)]

  async def test_a_refused_posting_leaves_the_differences_to_the_warning(self, books: Books) -> None:
    await books.result_of_2025("48211.37")
    await books.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": books.s.fiscal_period_id})
    with capture_logs() as logs:
      assert await books.book(PROFIT_ON_2091) is None
    assert [entry["alert"] for entry in logs if entry["log_level"] == "error" and entry.get("alert")] == [True]
    assert await books.omforingar() == []

  async def test_a_statement_the_database_refuses_leaves_the_import_its_transaction(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(session: AsyncSession, *_args: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    await books.result_of_2025("48211.37")
    monkeypatch.setattr(result_transfer.result_appropriation, "post_result_appropriation", fails)
    assert await books.book(PROFIT_ON_2091) is None
    assert await books.omforingar() == []


@pytest.mark.asyncio
async def test_the_import_worker_books_it_and_tells_it_in_place_of_the_difference(books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  monkeypatch.setattr(service, "sweep_bank_rows_after_sie_import", AsyncMock(return_value=None))
  session, s = books.session, books.s
  await insert_accounts(session, s.company_id, s.user_id, "3001")
  await books.result_of_2025("48211.37")
  source = "\n".join(
    [
      "#FLAGGA 0",
      "#SIETYP 4",
      "#RAR 0 20260101 20261231",
      "#IB 0 1930 48211.37",
      "#IB 0 2091 -48211.37",
      '#VER A 1 20260315 "Faktura"',
      "{",
      "#TRANS 1930 {} 100",
      "#TRANS 3001 {} -100",
      "}",
    ]
  )
  mappings = [mapping(account, account) for account in ("1930", "2091", "3001")]
  options = {"filename": "2026.se", "createFiscalPeriod": False, "importOpeningBalances": True, "importTransactions": True}
  job = await service.submit_sie_job(session, s.company_id, s.user_id, source, mappings, options)
  await job_worker.run_sie_worker(session, import_id=str(job["id"]), budget_ms=60_000)
  done = await session.execute(text("SELECT job_state, error_message, job_result FROM sie_imports WHERE id = :i"), {"i": job["id"]})
  state, error, result = done.one()
  assert (state, error) == ("completed", None)
  assert [line[4:] for line in await books.omforingar()] == [("2099", Decimal("48211.37"), 0), ("2091", 0, Decimal("48211.37"))]
  transfer = result["details"]["resultTransfer"]
  assert (transfer["from"], transfer["to"], transfer["amount"]) == ("2099", "2091", 48211.37)
  assert "openingBalanceDifferences" not in result["details"]
  assert "sie_result_transferred" in [notice["code"] for notice in result["notices"]]


def test_the_notice_says_what_was_booked_in_the_legacy_text_and_its_structured_twin() -> None:
  told, notice = result_transfer_notice(
    {"entryId": "entry-1", "voucher": "A1", "date": "2026-01-01", "from": "2099", "to": "2091", "amount": Decimal("48211.37")}
  )
  amount = r"48\s211,37\skr"
  assert re.match(rf"Föregående års resultat, {amount}, är omfört från konto 2099 till 2091 med verifikation A1 den 2026-01-01", told)
  assert told.endswith(", så att kontona stämmer med filens ingående balans.")
  assert (notice["code"], notice["severity"]) == ("sie_result_transferred", "info")
  assert re.fullmatch(amount, str(notice["params"].pop("amount")))
  assert notice["params"] == {"from": "2099", "to": "2091", "voucher": "A1", "date": "2026-01-01"}
