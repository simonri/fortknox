"""Port of src/lib/pos-sales/__tests__/{book-day,clearing-balance}.test.ts.

The TS faked the tables, the engine and the trial balance; here a day is booked for real and read back. A lost race is a competing
write between the draft and the claim."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pypdfium2
import pytest
import pytest_asyncio
from api.bookkeeping import document_service, posting_port
from api.models.user import User
from api.reports import trial_balance
from api.tests.fixtures.pg import scalar
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.webshops.conftest import row
from api.tests.webshops.pos_day_model import pos_day, tender, totals
from api.tests.webshops.pos_rows import SHA, insert_pos_connection, insert_pos_day
from api.webshop_orders.pos_book_day import book_pos_sales_day
from api.webshop_orders.pos_clearing_balance import get_pos_clearing_balance
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ISSUE = {"code": "prepaid_present", "message": "Förbetalda belopp finns"}


class Till:
  """The test user's company with an open 2026, the accounts of a card day, and one connected venue."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID, connection: UUID) -> None:
    self.session, self.company, self.user, self.period, self.connection = session, company, user, period, connection

  async def day(self, model: dict[str, Any] | None = None, **columns: Any) -> UUID:
    return await insert_pos_day(self.session, self.company, self.connection, model, **columns)

  async def book(self, day_id: Any, *, dry_run: bool = False, **input_: Any) -> dict[str, Any]:
    return await book_pos_sales_day(self.session, self.company, self.user.id, {"day_id": str(day_id), **input_}, dry_run=dry_run)

  async def stored(self, day_id: UUID) -> dict[str, Any]:
    return await row(self.session, "pos_sales_days", day_id)

  async def entries(self) -> list[str]:
    statement = text("SELECT status FROM journal_entries WHERE company_id = :c ORDER BY created_at")
    return list((await self.session.execute(statement, {"c": self.company})).scalars())


@pytest_asyncio.fixture
async def till(session: AsyncSession, company: UUID, user: User) -> Till:
  period = await insert_period(session, company, user.id)
  for account in ("1686", "1910", "1930", "3002", "2621"):
    await insert_account(session, company, user.id, account)
  return Till(session, company, user, period, await insert_pos_connection(session, company))


def after_draft(monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[Any]]) -> None:
  """`act` lands between the draft and the claim: another request got there first."""
  draft = posting_port.draft_journal_entry

  async def drafted(*args: Any, **kwargs: Any) -> Any:
    entry = await draft(*args, **kwargs)
    await act()
    return entry

  monkeypatch.setattr(posting_port, "draft_journal_entry", drafted)


def refused(outcome: dict[str, Any]) -> tuple[str, dict[str, Any]]:
  assert outcome["ok"] is False
  return outcome["code"], outcome.get("details") or {}


class TestBookPosSalesDay:
  async def test_books_the_day_claims_the_row_and_archives_the_report(self, till: Till) -> None:
    await upsert_settings(till.session, till.company, till.user.id, company_name="Exempel AB", org_number="556677-8899")
    day_id = await till.day()
    outcome = await till.book(day_id, expected_raw_sha256=SHA)
    assert (outcome["ok"], outcome["created"], "warnings" in outcome) == (True, True, False)
    data = outcome["data"]
    assert (data["entry_date"], data["business_date"], data["gross"]) == ("2026-09-30", "2026-09-30", 112)

    entry = await row(till.session, "journal_entries", UUID(data["journal_entry_id"]))
    assert (entry["status"], entry["voucher_series"], entry["voucher_number"]) == ("posted", data["voucher_series"], data["voucher_number"])
    assert (entry["fiscal_period_id"], entry["source_type"], entry["source_id"]) == (till.period, "pos_daily_sales", day_id)
    assert entry["description"] == "Dagskassa 2026-09-30 Restaurang Exempel (Heynow)"
    assert entry["notes"] == "Kvitto 1001-1001, 1 st. Underlag: dagsrapport kassa."
    lines = await till.session.execute(
      text("SELECT account_number, debit_amount, credit_amount, line_description FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"),
      {"e": entry["id"]},
    )
    assert [tuple(line) for line in lines] == [
      ("1686", 112, 0, "Kortbetalningar"),
      ("3002", 0, 100, "Försäljning 12 % moms"),
      ("2621", 0, 12, "Utgående moms 12 %"),
    ]
    stored = await till.stored(day_id)
    assert (stored["journal_entry_id"], stored["status"], stored["booked_by"], stored["review_reasons"]) == (entry["id"], "booked", till.user.id, [])
    assert stored["booked_at"] is not None

    document = await row(till.session, "document_attachments", UUID(data["underlag_document_id"]))
    assert document["file_name"] == "Dagsrapport_kassa_Restaurang_Exempel_2026-09-30.pdf"
    assert (document["upload_source"], document["journal_entry_id"]) == ("system", entry["id"])
    stored_file = await document_service.download_documents_bucket_object(document["storage_path"])
    printed = pypdfium2.PdfDocument(stored_file.data)[0].get_textpage().get_text_range()
    assert f"Verifikat {data['voucher_series']}{data['voucher_number']}" in printed
    assert "Exempel AB" in printed

  async def test_previews_on_a_dry_run_and_writes_nothing(self, till: Till) -> None:
    day_id = await till.day()
    before = await till.stored(day_id)
    outcome = await till.book(day_id, dry_run=True)
    preview = outcome["preview"]
    assert (outcome["ok"], outcome["dryRun"], preview["raw_sha256"], preview["business_date"]) == (True, True, SHA, "2026-09-30")
    assert (preview["journal_entry"]["total_debit"], preview["journal_entry"]["total_credit"]) == (112, 112)
    assert await till.entries() == []
    assert await till.stored(day_id) == before

  async def test_refuses_a_booked_a_changed_an_empty_and_an_unknown_day(self, till: Till) -> None:
    day_id = await till.day()
    code, details = refused(await till.book(day_id, expected_raw_sha256="b" * 64))
    assert (code, details) == ("POS_DAY_CHANGED", {"raw_sha256": SHA})
    empty = await till.day(pos_day(businessDate="2026-10-01", sales=totals(0, 0), vatGroups=[], tenders=[]))
    assert refused(await till.book(empty)) == ("POS_DAY_EMPTY", {"business_date": "2026-10-01"})
    for unknown in (uuid4(), "nope"):
      assert refused(await till.book(unknown)) == ("POS_DAY_NOT_FOUND", {"day_id": str(unknown)})
    assert await till.entries() == []

    booked = await till.book(day_id)
    code, details = refused(await till.book(day_id))
    assert (code, details) == ("POS_DAY_ALREADY_BOOKED", {"journal_entry_id": booked["data"]["journal_entry_id"]})
    assert await till.entries() == ["posted"]

  async def test_never_books_another_companys_day(self, till: Till) -> None:
    day_id = await till.day()
    outcome = await book_pos_sales_day(till.session, uuid4(), till.user.id, {"day_id": str(day_id)})
    assert refused(outcome)[0] == "POS_DAY_NOT_FOUND"

  async def test_refuses_provider_issues_until_acknowledged_and_a_missing_account_always(self, till: Till) -> None:
    day_id = await till.day(pos_day(issues=[ISSUE]))
    code, details = refused(await till.book(day_id))
    assert (code, details["acknowledgeable"]) == ("POS_DAY_NEEDS_REVIEW", True)
    assert (await till.book(day_id, acknowledge_issues=True))["ok"] is True

    unmapped = await till.day(pos_day(businessDate="2026-10-01", tenders=[tender("invoice", 112, method="faktura")]))
    code, details = refused(await till.book(unmapped, acknowledge_issues=True))
    assert (code, details["acknowledgeable"]) == ("POS_DAY_NEEDS_REVIEW", False)

  async def test_refuses_a_locked_date_before_drafting_anything(self, till: Till) -> None:
    await upsert_settings(till.session, till.company, till.user.id, bookkeeping_locked_through=date(2026, 9, 30))
    code, details = refused(await till.book(await till.day()))
    assert (code, details) == ("PERIOD_LOCKED", {"reason": "company_lock_date_covers", "entry_date": "2026-09-30"})
    assert await till.entries() == []

  async def test_refuses_a_day_no_fiscal_year_covers(self, till: Till) -> None:
    day_id = await till.day(pos_day(businessDate="2025-12-31"))
    assert refused(await till.book(day_id)) == ("POS_DAY_NO_FISCAL_PERIOD", {"entry_date": "2025-12-31"})

  async def test_answers_already_booked_when_the_live_voucher_index_refuses_the_draft(self, till: Till) -> None:
    day_id = await till.day()
    lines = [("1930", Decimal(112), 0), ("3002", 0, Decimal(112))]
    entry, _ = await insert_entry(till.session, till.company, till.user.id, till.period, lines, status="draft", source_type="pos_daily_sales")
    await till.session.execute(text("UPDATE journal_entries SET source_id = :d WHERE id = :e"), {"d": day_id, "e": entry})
    assert refused(await till.book(day_id)) == ("POS_DAY_ALREADY_BOOKED", {"day_id": str(day_id)})

  async def test_cancels_its_draft_when_another_booking_claimed_the_day_first(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    day_id = await till.day()
    lines = [("1930", Decimal(112), 0), ("3002", 0, Decimal(112))]
    other, _ = await insert_entry(till.session, till.company, till.user.id, till.period, lines)

    async def claim() -> None:
      await till.session.execute(text("UPDATE pos_sales_days SET journal_entry_id = :e WHERE id = :d"), {"e": other, "d": day_id})

    after_draft(monkeypatch, claim)
    assert refused(await till.book(day_id)) == ("POS_DAY_ALREADY_BOOKED", {"journal_entry_id": str(other)})
    assert sorted(await till.entries()) == ["cancelled", "posted"]

  async def test_cancels_its_draft_when_a_newer_fetch_replaced_the_day(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    day_id = await till.day()

    async def refetch() -> None:
      await till.session.execute(text("UPDATE pos_sales_days SET raw_sha256 = :s WHERE id = :d"), {"s": "c" * 64, "d": day_id})

    after_draft(monkeypatch, refetch)
    assert refused(await till.book(day_id)) == ("POS_DAY_CHANGED", {"raw_sha256": "c" * 64})
    assert await till.entries() == ["cancelled"]

  async def test_unlinks_the_day_and_cancels_the_draft_when_the_commit_fails(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    async def commit(*_: Any, **__: Any) -> Any:
      raise RuntimeError("commit_journal_entry failed")

    monkeypatch.setattr(posting_port, "commit_journal_entry", commit)
    day_id = await till.day()
    assert refused(await till.book(day_id))[0] == "POS_DAY_BOOKING_FAILED"
    stored = await till.stored(day_id)
    assert (stored["journal_entry_id"], stored["status"]) == (None, "ready")
    assert await till.entries() == ["cancelled"]

  async def test_finishes_the_booking_when_the_commit_posted_but_its_answer_was_lost(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    commit = posting_port.commit_journal_entry

    async def lost(*args: Any, **kwargs: Any) -> Any:
      await commit(*args, **kwargs)
      raise RuntimeError("fetch failed")

    monkeypatch.setattr(posting_port, "commit_journal_entry", lost)
    day_id = await till.day()
    outcome = await till.book(day_id)
    entry = await row(till.session, "journal_entries", UUID(outcome["data"]["journal_entry_id"]))
    assert (outcome["data"]["voucher_number"], entry["status"]) == (entry["voucher_number"], "posted")
    stored = await till.stored(day_id)
    assert (stored["journal_entry_id"], stored["status"]) == (entry["id"], "booked")

  async def test_keeps_the_booking_when_the_report_cannot_be_archived_and_says_so(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> Any:
      raise RuntimeError("storage down")

    monkeypatch.setattr(document_service, "upload_document", down)
    day_id = await till.day()
    outcome = await till.book(day_id)
    assert (outcome["ok"], outcome["data"]["underlag_document_id"]) == (True, None)
    assert [warning["code"] for warning in outcome["warnings"]] == ["POS_DAY_UNDERLAG_NOT_ARCHIVED"]
    assert (await till.stored(day_id))["status"] == "booked"


def takings(business_date: str, *tenders: dict[str, Any]) -> dict[str, Any]:
  return pos_day(businessDate=business_date, tenders=list(tenders) or [tender("card", 10_000, tips=200), tender("swish", 1_500.5), tender("cash", 800)])


class TestPosClearingBalance:
  async def test_reads_the_clearing_account_as_of_the_date_and_the_unbooked_days_beside_it(self, till: Till) -> None:
    async def entry(day: date, amount: int, *, debit: str, credit: str) -> UUID:
      lines = [(debit, Decimal(amount), 0), (credit, 0, Decimal(amount))]
      return (await insert_entry(till.session, till.company, till.user.id, till.period, lines, entry_date=day))[0]

    sold = await entry(date(2026, 10, 1), 52_000, debit="1686", credit="3002")
    await entry(date(2026, 10, 2), 40_500, debit="1930", credit="1686")
    await entry(date(2026, 10, 23), 7_000, debit="1686", credit="3002")
    await till.day(takings("2026-10-20"))
    await till.day(takings("2026-10-21"), status="needs_review")
    await till.day(takings("2026-10-19"), status="booked", booked_at=datetime.now(UTC), journal_entry_id=sold)
    await till.day(takings("2026-10-25"))
    await till.day(takings("2026-10-18", tender("cash", 300)))
    assert await get_pos_clearing_balance(till.session, till.company, as_of="2026-10-22") == {
      "ok": True,
      "data": {
        "as_of": "2026-10-22",
        "accounts": ["1686"],
        "ledger_balance": 11_500,
        "fiscal_period_id": str(till.period),
        "unbooked_days": 2,
        "unbooked_amount": 23_001,
      },
    }

  async def test_answers_not_found_for_a_company_without_a_till(self, session: AsyncSession, company: UUID) -> None:
    outcome = await get_pos_clearing_balance(session, company, as_of="2026-10-22")
    assert refused(outcome) == ("POS_CONNECTION_NOT_FOUND", {"connection_id": None})

  async def test_has_no_ledger_balance_without_a_fiscal_year_and_none_when_every_kind_books_to_a_cash_ledger(self, till: Till) -> None:
    no_year = (await get_pos_clearing_balance(till.session, till.company, as_of="2024-10-22"))["data"]
    assert (no_year["ledger_balance"], no_year["fiscal_period_id"], no_year["accounts"]) == (None, None, ["1686"])

    await till.day(takings("2026-10-20"))
    settings = '{"tender_accounts": {"card": "1930", "swish": "1930"}}'
    await till.session.execute(text("UPDATE pos_connections SET settings = CAST(:s AS jsonb) WHERE id = :id"), {"s": settings, "id": till.connection})
    straight = (await get_pos_clearing_balance(till.session, till.company, as_of="2026-10-22"))["data"]
    assert (straight["accounts"], straight["ledger_balance"], straight["unbooked_days"], straight["unbooked_amount"]) == ([], 0, 0, 0)

  async def test_fails_as_a_read_failure_when_the_trial_balance_does(self, till: Till, monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout(*_: Any, **__: Any) -> Any:
      raise RuntimeError("statement timeout")

    monkeypatch.setattr(trial_balance, "generate_trial_balance", timeout)
    assert refused(await get_pos_clearing_balance(till.session, till.company, as_of="2026-10-22"))[0] == "POS_READ_FAILED"
    assert await scalar(till.session, "SELECT 1") == 1
