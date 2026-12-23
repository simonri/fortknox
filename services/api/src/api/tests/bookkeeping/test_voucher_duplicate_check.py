"""Port of src/lib/bookkeeping/__tests__/voucher-duplicate-check.test.ts (8 cases), on real rows: the twins and booked
bank rows detect_voucher_duplicates finds for a typed verifikat, and the guard that asks it. Added beside them: the
edges the TS's queued mock could not show (another company, date, status, currency, the window, every anchor).
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.voucher_duplicate_check import detect_voucher_duplicates
from api.bookkeeping.voucher_warnings_guard import run_voucher_warnings_guard
from api.common.composition import voucher_block_warnings
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_cash_account,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_journal_entry,
  insert_transaction,
  seed_company,
)
from api.tests.reconciliation.rows import failing_statements
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

DAY = date(2026, 8, 27)
# The agent's re-post of 2026-09-25: the same purchase, 2641 where the first run had 2640.
REPOST: dict[str, Any] = {
  "entry_date": "2026-08-27",
  "description": "Förbrukningsvaror",
  "lines": [
    {"account_number": "5460", "debit_amount": 1600, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 400, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 2000},
  ],
}
FIRST_RUN_LINES = (Line("5460", debit_amount=1600), Line("2640", debit_amount=400), Line("1930", credit_amount=2000))


async def first_run(session: AsyncSession, s: Seeded, **over: Any) -> UUID:
  entry: dict[str, Any] = {
    "voucher_series": "V",
    "voucher_number": 424,
    "entry_date": DAY,
    "description": "Förbrukningsvaror",
    "lines": FIRST_RUN_LINES,
    **over,
  }
  return await insert_posted_journal_entry(session, s, **entry)


async def bank_voucher(session: AsyncSession, s: Seeded, lines: Sequence[Line] = FIRST_RUN_LINES) -> UUID:
  """The verifikat that books the bank row: another text than the repost's, so it is no twin."""
  return await insert_posted_journal_entry(session, s, voucher_number=12, entry_date=DAY, description="Kortköp", lines=lines)


async def bank_row(session: AsyncSession, s: Seeded, *, booked_by: UUID | None = None, **over: Any) -> UUID:
  cash = over.pop("cash_account_id", None) or await insert_cash_account(session, s.company_id, over.pop("ledger", "1930"))
  row: dict[str, Any] = {"amount": -2000, "transaction_date": date(2026, 8, 28), "description": "Kortköp", **over}
  return await insert_transaction(session, s.company_id, s.user_id, cash_account_id=cash, journal_entry_id=booked_by, **row)


class TestDetectVoucherDuplicates:
  async def test_finds_a_posted_voucher_with_the_same_date_text_and_amounts_whatever_accounts_it_used(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    twin = await first_run(session, s, description="  förbrukningsvaror ")
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == [
      {
        "code": "POSSIBLE_DUPLICATE_VOUCHER",
        "message_sv": (
          "Verifikation V424 har samma datum, text och belopp. Bokför inte samma affärshändelse två gånger: "
          + "är den befintliga fel, rätta den i stället för att bokföra en ny."
        ),
        "message_en": (
          "Voucher V424 has the same date, text and amounts. Do not book one business event twice: "
          + "if the existing voucher is wrong, correct it instead of posting a new one."
        ),
        "details": {"journal_entry_id": str(twin), "voucher": "V424", "entry_date": "2026-08-27"},
      }
    ]

  async def test_never_finds_the_draft_being_committed_as_its_own_twin_nor_a_voucher_with_other_amounts_or_text(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    twin = await first_run(session, s)
    assert await detect_voucher_duplicates(session, s.company_id, REPOST, exclude_journal_entry_id=str(twin)) == []

    other = await seed_company(session)
    await first_run(session, other, description="Kontorsmaterial")
    await first_run(session, other, voucher_number=425, lines=(Line("2640", debit_amount=2000), Line("1930", credit_amount=2000)))
    assert await detect_voucher_duplicates(session, other.company_id, REPOST) == []

  async def test_a_twin_is_posted_in_the_company_on_the_same_date(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await first_run(session, s, entry_date=date(2026, 8, 26))
    draft = await insert_draft_journal_entry(session, s, entry_date=DAY, description="Förbrukningsvaror")
    await insert_lines(session, draft, FIRST_RUN_LINES)
    await first_run(session, await seed_company(session))
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == []

  async def test_a_verifikat_without_a_text_has_no_twin(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await first_run(session, s, description=" ")
    assert await detect_voucher_duplicates(session, s.company_id, {**REPOST, "description": ""}) == []

  async def test_finds_a_booked_bank_row_of_the_same_account_that_already_books_the_money(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await bank_voucher(session, s)
    row = await bank_row(session, s, booked_by=entry)
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == [
      {
        "code": "BANK_MOVEMENT_ALREADY_BOOKED",
        "message_sv": (
          "Bankraden 2026-08-28 på 2\u00a0000,00 kr på konto 1930 är redan bokförd som A12. Samma pengar bokförs bara en gång: "
          + "hör underlaget till den raden, koppla det till A12 i stället."
        ),
        "message_en": (
          "The bank row of 2026-08-28 for 2\u00a0000,00 kr on account 1930 is already booked as A12. The same money is booked once: "
          + "if the underlag belongs to that row, attach it to A12 instead."
        ),
        "details": {
          "transaction_id": str(row),
          "transaction_date": "2026-08-28",
          "amount": Decimal(-2000),
          "account": "1930",
          "journal_entry_id": str(entry),
          "voucher": "A12",
        },
      }
    ]

  async def test_a_row_booked_through_a_voucher_link_counts_and_an_unbooked_row_of_the_same_amount_does_not_hide_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await bank_voucher(session, s)
    cash = await insert_cash_account(session, s.company_id, "1930")
    await bank_row(session, s, cash_account_id=cash)
    linked = await bank_row(session, s, cash_account_id=cash, transaction_date=date(2026, 8, 20))
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:c, :u, :t, :e, -2000, 'bank_line')
      """),
      {"c": s.company_id, "u": s.user_id, "t": linked, "e": entry},
    )
    [warning] = await detect_voucher_duplicates(session, s.company_id, REPOST)
    assert (warning["code"], warning["details"]["transaction_id"]) == ("BANK_MOVEMENT_ALREADY_BOOKED", str(linked))

  async def test_leaves_a_bank_row_alone_when_no_live_verifikat_anchors_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await bank_row(session, s)
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == []

  async def test_leaves_a_bank_line_alone_when_no_bank_account_feeds_that_ledger_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await bank_row(session, s, booked_by=await bank_voucher(session, s, (Line("5460", debit_amount=2000), Line("1940", credit_amount=2000))), ledger="1940")
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == []

  async def test_the_row_moves_the_money_the_same_way(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    refund = await bank_voucher(session, s, (Line("1930", debit_amount=2000), Line("5460", credit_amount=2000)))
    await bank_row(session, s, booked_by=refund, amount=2000)
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == []

  @pytest.mark.parametrize(
    ("day", "found"), [(date(2026, 8, 19), False), (date(2026, 8, 20), True), (date(2026, 9, 3), True), (date(2026, 9, 4), False)], ids=str
  )
  async def test_the_row_lies_within_seven_days_of_the_voucher(self, session: AsyncSession, day: date, found: bool) -> None:
    s = await seed_company(session)
    await bank_row(session, s, booked_by=await bank_voucher(session, s), transaction_date=day)
    assert bool(await detect_voucher_duplicates(session, s.company_id, REPOST)) is found

  async def test_a_row_in_another_currency_is_not_the_money(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row = await bank_row(session, s, cash_account_id=await insert_cash_account(session, s.company_id, "1930", currency="EUR"))
    await session.execute(text("UPDATE transactions SET currency = 'EUR' WHERE id = :t"), {"t": row})
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": row, "e": await bank_voucher(session, s)})
    assert await detect_voucher_duplicates(session, s.company_id, REPOST) == []


class TestRunVoucherWarningsGuard:
  @pytest.fixture(autouse=True)
  def _no_block_warnings(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voucher_block_warnings, "VOUCHER_BLOCK_WARNINGS", ())

  async def test_refuses_until_every_warning_is_acknowledged_then_lets_the_booking_through_with_them(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await first_run(session, s)
    log = structlog.get_logger()
    refused = await run_voucher_warnings_guard(session, s.company_id, REPOST, log, acknowledged=[])  # type: ignore[arg-type]
    assert not refused["ok"]
    assert refused["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    passed = await run_voucher_warnings_guard(session, s.company_id, REPOST, log, acknowledged=["POSSIBLE_DUPLICATE_VOUCHER"])  # type: ignore[arg-type]
    assert passed["ok"]
    assert [w["code"] for w in passed["acknowledged"]] == ["POSSIBLE_DUPLICATE_VOUCHER"]

  async def test_skips_the_duplicate_half_when_the_door_judges_duplicates_itself(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await first_run(session, s)
    result = await run_voucher_warnings_guard(session, s.company_id, REPOST, structlog.get_logger(), check_duplicates=False)  # type: ignore[arg-type]
    assert result == {"ok": True, "acknowledged": []}

  async def test_fails_open_when_the_duplicate_lookup_errors_and_the_booking_can_continue(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await first_run(session, s)
    with capture_logs() as logs:
      async with failing_statements(session, "FROM journal_entries je", "boom", "57014"):
        result = await run_voucher_warnings_guard(session, s.company_id, REPOST, structlog.get_logger())  # type: ignore[arg-type]
    assert result == {"ok": True, "acknowledged": []}
    assert [entry["event"] for entry in logs] == ["voucher duplicate detection failed (continuing)"]
    # The failed read left the transaction usable.
    assert await session.scalar(text("SELECT 1")) == 1
