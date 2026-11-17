"""Port of src/lib/bookkeeping/__tests__/engine.test.ts (52 cases), case for case. test_engine.py (bookkeeping.api.01)
holds further engine cases of its own; this file is the TS file's counterpart.

Accounted mocked the Supabase client and read back the payloads it was handed. Here every case runs the engine
against the migrated database with its integrity triggers, and asserts the rows it left. Where a TS case made a
Supabase call fail or answer something the database cannot be asked to produce (a legacy negative-side line the
CHECKs now refuse, a lost CAS, a failed line insert), the Python case makes that one engine call fail or answer the
same, through the seams in engine_api05.
"""

import re
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.accounts import account_backfill
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotReverseStornoError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalLineBothSidesNonZeroError,
  JournalLineNegativeAmountError,
  get_unused_voucher_allocation,
)
from api.common.shared_types import JournalEntryStatus
from api.models.bookkeeping import JournalEntryStatus as JournalEntryStatusEnum
from api.sie import service as sie
from api.tests.bookkeeping.engine_api05 import count_statements, pg_failure, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_transaction
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


def L(account: str, debit: Any = 0, credit: Any = 0, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


def entry_input(s: Seeded, lines: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-06",
    "description": "Test",
    "source_type": "manual",
    "lines": lines,
    **overrides,
  }


async def post(session: AsyncSession, s: Seeded, lines: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  return await engine.create_journal_entry(session, s.company_id, s.user_id, entry_input(s, lines, **overrides))


async def row(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  return dict((await session.execute(text(sql), params)).mappings().one())


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


# ── validateBalance ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestValidateBalance:
  def test_balanced_entry_is_valid(self) -> None:
    assert engine.validate_balance([L("1930", 1000), L("3001", 0, 1000)]) == (True, 1000, 1000)

  def test_unbalanced_entry_is_not_valid(self) -> None:
    assert engine.validate_balance([L("1930", 1000), L("3001", 0, 500)]) == (False, 1000, 500)

  def test_zero_amounts_are_not_valid(self) -> None:
    assert engine.validate_balance([L("1930"), L("3001")]) == (False, 0, 0)

  def test_floating_point_edge_case_33_33_33_33_33_34_is_valid(self) -> None:
    assert engine.validate_balance([L("1930", 33.33), L("1930", 33.33), L("1930", 33.34), L("3001", 0, 100)]) == (True, 100, 100)

  def test_single_line_only_debit_is_not_valid(self) -> None:
    assert engine.validate_balance([L("1930", 500)])[0] is False


# ── assertLinesWellFormed ───────────────────────────────────────────────────────────────────────────────────────────


class TestAssertLinesWellFormed:
  def test_accepts_one_non_negative_side_per_line(self) -> None:
    engine.assert_lines_well_formed([L("6110", 16000), L("3740", 0, 0.25), L("2440", 0, 15999.75)])

  def test_rejects_a_negative_debit_even_though_the_entry_balances_arithmetically(self) -> None:
    lines = [L("6110", 16000), L("3740", -0.25), L("2440", 0, 15999.75)]
    assert engine.validate_balance(lines)[0] is True
    with pytest.raises(JournalLineNegativeAmountError) as raised:
      engine.assert_lines_well_formed(lines)
    assert (raised.value.code, raised.value.accountNumber, raised.value.debitAmount) == ("JOURNAL_LINE_NEGATIVE_AMOUNT", "3740", -0.25)

  def test_rejects_a_negative_credit(self) -> None:
    with pytest.raises(JournalLineNegativeAmountError):
      engine.assert_lines_well_formed([L("1510", 999.5), L("3001", 0, 1000), L("3740", 0, -0.5)])

  def test_rejects_a_line_carrying_both_sides_even_though_the_entry_balances(self) -> None:
    lines = [L("1930", 100, 100), L("1930", 50), L("3001", 0, 50)]
    assert engine.validate_balance(lines)[0] is True
    with pytest.raises(JournalLineBothSidesNonZeroError) as raised:
      engine.assert_lines_well_formed(lines)
    e = raised.value
    assert (e.code, e.accountNumber, e.debitAmount, e.creditAmount) == ("JOURNAL_LINE_BOTH_SIDES_NONZERO", "1930", 100, 100)

  def test_rejects_both_sides_even_when_they_do_not_cancel(self) -> None:
    with pytest.raises(JournalLineBothSidesNonZeroError):
      engine.assert_lines_well_formed([L("1930", 100, 40), L("3001", 0, 60)])

  def test_reports_the_negative_side_first_when_a_line_is_both_negative_and_two_sided(self) -> None:
    with pytest.raises(JournalLineNegativeAmountError):
      engine.assert_lines_well_formed([L("1930", -100, 100), L("3001", 0, 100)])

  def test_accepts_a_zero_line_the_balance_check_owns_the_empty_entry(self) -> None:
    engine.assert_lines_well_formed([L("1930"), L("3001")])


# ── malformed lines refused before any write (#2551) ───────────────────────────────────────────────────────────────


class TestRefusesMalformedLinesBeforeAnyWrite:
  @pytest.mark.asyncio
  async def test_create_draft_entry_throws_negative_amount_and_never_touches_the_database(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    statements = count_statements(monkeypatch, session)
    lines = [L("6110", 16000), L("3740", -0.25), L("2440", 0, 15999.75)]
    period = {"fiscal_period_id": "period-1", "entry_date": "2024-01-01", "description": "Leverantörsfaktura 374", "source_type": "supplier_invoice_registered"}
    with pytest.raises(JournalLineNegativeAmountError):
      await engine.create_draft_entry(session, "company-1", "user-1", {**period, "lines": lines})
    assert statements.sql == []

  @pytest.mark.asyncio
  async def test_create_draft_entry_throws_both_sides_and_never_touches_the_database(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    statements = count_statements(monkeypatch, session)
    period = {"fiscal_period_id": "period-1", "entry_date": "2026-01-01", "description": "Nollverifikat", "source_type": "manual"}
    with pytest.raises(JournalLineBothSidesNonZeroError):
      await engine.create_draft_entry(session, "company-1", "user-1", {**period, "lines": [L("1930", 100, 100), L("3001")]})
    assert statements.sql == []

  @pytest.mark.asyncio
  async def test_create_journal_entry_throws_before_the_atomic_draft_and_commit_reach_the_database(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    statements = count_statements(monkeypatch, session)
    period = {"fiscal_period_id": "period-1", "entry_date": "2026-01-01", "description": "Nollverifikat", "source_type": "manual"}
    with pytest.raises(JournalLineBothSidesNonZeroError):
      await engine.create_journal_entry(session, "company-1", "user-1", {**period, "lines": [L("1930", 100, 100), L("1930", 50), L("3001", 0, 50)]})
    assert statements.sql == []

  @pytest.mark.asyncio
  async def test_replace_opening_balance_entry_throws_before_the_replacement_touches_the_database(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[Any] = []

    async def rpc(*args: Any) -> Any:
      calls.append(args)
      return []

    monkeypatch.setattr(sie, "commit_opening_balance_replacement", rpc)
    statements = count_statements(monkeypatch, session)
    period = {"fiscal_period_id": "period-1", "entry_date": "2026-01-01", "description": "Ingående balanser", "source_type": "opening_balance"}
    with pytest.raises(JournalLineBothSidesNonZeroError):
      await engine.replace_opening_balance_entry(
        session, "company-1", "user-1", "entry-1", {**period, "lines": [L("1930", 100, 100), L("1930", 50), L("2081", 0, 50)]}
      )
    assert statements.sql == []
    assert calls == []


# ── reverseEntry: legacy negative-side lines ────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reverse_entry_a_debit_minus_0_25_original_becomes_debit_0_25_on_the_storno_never_credit_minus_0_25(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  s = await seeded(session, "6110", "3740", "2440")
  original = await post(session, s, [L("6110", 16000), L("3740", 0, 0.25), L("2440", 0, 15999.75)], source_type="supplier_invoice_registered")
  # The legacy row the CHECKs refuse today: debit -0.25 on 3740, as an old verifikat may still hold it.
  legacy = {
    **original,
    "lines": [{**line, "debit_amount": -0.25, "credit_amount": 0} if line["account_number"] == "3740" else line for line in original["lines"]],
  }
  real = engine._entry_with_lines

  async def first_read_legacy(session: AsyncSession, entry_id: str) -> Any:
    return legacy if entry_id == original["id"] else await real(session, entry_id)

  monkeypatch.setattr(engine, "_entry_with_lines", first_read_legacy)
  storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
  by_account = {line["account_number"]: line for line in storno["lines"]}
  assert (by_account["6110"]["debit_amount"], by_account["6110"]["credit_amount"]) == (0, 16000)
  assert (by_account["3740"]["debit_amount"], by_account["3740"]["credit_amount"]) == (0.25, 0)
  assert (by_account["2440"]["debit_amount"], by_account["2440"]["credit_amount"]) == (15999.75, 0)
  assert all(line["debit_amount"] >= 0 and line["credit_amount"] >= 0 for line in storno["lines"])


# ── getSwedishLocalDate ─────────────────────────────────────────────────────────────────────────────────────────────


class TestGetSwedishLocalDate:
  def test_returns_a_date_string_in_yyyy_mm_dd_format(self) -> None:
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", engine.get_swedish_local_date())

  def test_returns_a_valid_date(self) -> None:
    date.fromisoformat(engine.get_swedish_local_date())


# ── createDraftEntry: line-insert failure ───────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_draft_entry_sets_status_to_cancelled_not_delete_when_the_line_insert_fails(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  s = await seeded(session, "1930", "3001")

  async def failing(session: AsyncSession, entry_id: str, values: Any) -> None:
    raise pg_failure("Line insert failed")

  monkeypatch.setattr(engine, "_insert_lines", failing)
  with pytest.raises(BookkeepingDatabaseError):
    await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, [L("1930", 1000), L("3001", 0, 1000)]))
  assert await rows(session, "SELECT status FROM journal_entries WHERE company_id = :c", c=s.company_id) == [{"status": "cancelled"}]


# ── createDraftEntry: date/period cross-validation ──────────────────────────────────────────────────────────────────


class TestDatePeriodCrossValidation:
  VALID = [L("1930", 1000), L("3001", 0, 1000)]

  async def period_2025(self, session: AsyncSession) -> Seeded:
    s = await seeded(session, "1930", "3001")
    fp = await insert_fiscal_period(session, s.user_id, s.company_id, name="FY 2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    return Seeded(s.user_id, s.company_id, fp)

  @pytest.mark.asyncio
  async def test_persists_the_caller_bank_snapshot_on_the_draft_header_before_creating_its_lines(self, session: AsyncSession) -> None:
    s = await seeded(session, "1930", "3001")
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000)
    context = [{"transaction_id": str(tx), "cash_account_id": None, "settlement_account": "1930", "date": "2026-06-01", "amount": 1000, "currency": "SEK"}]
    draft = await engine.create_draft_entry(
      session,
      s.company_id,
      s.user_id,
      entry_input(
        s, self.VALID, entry_date="2026-06-01", description="Bank source", source_type="bank_transaction", source_id=str(tx), bank_booking_context=context
      ),
    )
    assert (await row(session, "SELECT bank_booking_context FROM journal_entries WHERE id = :id", id=draft["id"]))["bank_booking_context"] == context

  @pytest.mark.asyncio
  async def test_rejects_entry_date_before_period_start(self, session: AsyncSession) -> None:
    s = await self.period_2025(session)
    with pytest.raises(EntryDateOutsideFiscalPeriodError, match='Entry date 2024-12-15 is outside fiscal period "FY 2025"'):
      await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, entry_date="2024-12-15"))

  @pytest.mark.asyncio
  async def test_rejects_entry_date_after_period_end(self, session: AsyncSession) -> None:
    s = await self.period_2025(session)
    with pytest.raises(EntryDateOutsideFiscalPeriodError, match='Entry date 2026-01-15 is outside fiscal period "FY 2025"'):
      await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, entry_date="2026-01-15"))

  @pytest.mark.asyncio
  async def test_accepts_entry_date_within_period(self, session: AsyncSession) -> None:
    s = await self.period_2025(session)
    draft = await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, entry_date="2025-06-15"))
    assert draft["status"] == "draft"
    assert UUID(draft["id"])

  @pytest.mark.asyncio
  async def test_accepts_entry_date_on_period_start_boundary(self, session: AsyncSession) -> None:
    s = await self.period_2025(session)
    assert await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, entry_date="2025-01-01"))

  @pytest.mark.asyncio
  async def test_accepts_entry_date_on_period_end_boundary(self, session: AsyncSession) -> None:
    s = await self.period_2025(session)
    assert await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, entry_date="2025-12-31"))

  @pytest.mark.asyncio
  async def test_throws_when_fiscal_period_not_found(self, session: AsyncSession) -> None:
    s = await seeded(session, "1930", "3001")
    with pytest.raises(FiscalPeriodNotFoundError, match="Fiscal period not found"):
      await engine.create_draft_entry(session, s.company_id, s.user_id, entry_input(s, self.VALID, fiscal_period_id="nonexistent", entry_date="2025-06-15"))


@pytest.mark.asyncio
async def test_journal_entry_status_includes_cancelled() -> None:
  status: JournalEntryStatus = "cancelled"
  assert status in ["draft", "posted", "reversed", "cancelled"]
  assert JournalEntryStatusEnum("cancelled") == "cancelled"


# ── createDraftEntry: on-demand BAS account backfill ───────────────────────────────────────────────────────────────


class TestBasAccountBackfill:
  LINES = [L("2440", 11231.25), L("1930", 0, 11231), L("3740", 0, 0.25)]

  @pytest.mark.asyncio
  async def test_seeds_a_missing_standard_bas_account_and_proceeds(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "2440", "1930")
    calls: list[tuple[Any, ...]] = []

    async def backfill(session: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
      calls.append((str(company_id), str(user_id), list(numbers)))
      from api.tests.bookkeeping.engine_fakes import insert_accounts

      await insert_accounts(session, s.company_id, s.user_id, "3740")
      return ["3740"]

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
    entry = await engine.create_draft_entry(
      session,
      s.company_id,
      s.user_id,
      entry_input(s, self.LINES, entry_date="2026-06-08", description="Utbetalning leverantörsfaktura", source_type="supplier_invoice_paid"),
    )
    assert entry["status"] == "draft"
    assert calls == [(str(s.company_id), str(s.user_id), ["3740"])]
    assert all(line["account_id"] for line in entry["lines"])

  @pytest.mark.asyncio
  async def test_still_throws_accounts_not_in_chart_when_the_account_is_not_seedable(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "2440", "1930")
    calls: list[Any] = []

    async def backfill(*args: Any) -> list[str]:
      calls.append(args)
      return []

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
    with pytest.raises(AccountsNotInChartError):
      await engine.create_draft_entry(
        session,
        s.company_id,
        s.user_id,
        entry_input(s, self.LINES, entry_date="2026-06-08", description="Utbetalning leverantörsfaktura", source_type="supplier_invoice_paid"),
      )
    assert len(calls) == 1


# ── reverseEntry: entry_date ────────────────────────────────────────────────────────────────────────────────────────

RENT = [L("5010", 10000), L("1930", 0, 10000)]


class TestReversalDate:
  @pytest.mark.asyncio
  async def test_uses_the_original_entry_date_when_no_reversal_date_is_provided(self, session: AsyncSession) -> None:
    s = await seeded(session, "5010", "1930")
    original = await post(session, s, RENT, entry_date="2026-11-15", description="Hyra november")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["entry_date"] == "2026-11-15"

  @pytest.mark.asyncio
  async def test_uses_an_explicit_reversal_date_when_provided(self, session: AsyncSession) -> None:
    s = await seeded(session, "5010", "1930")
    original = await post(session, s, RENT, entry_date="2026-11-15", description="Hyra november")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"], "2026-12-01")
    assert storno["entry_date"] == "2026-12-01"


# ── reverseEntry: unused voucher allocation ─────────────────────────────────────────────────────────────────────────


class TestUnusedVoucherAllocation:
  async def series_b_original(self, session: AsyncSession, s: Seeded) -> dict[str, Any]:
    # Voucher B41, so the storno's allocation is B42.
    await session.execute(
      text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, 'B', 40)"),
      {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id},
    )
    original = await post(session, s, RENT, entry_date="2026-11-15", description="Hyra november", voucher_series="B")
    assert original["voucher_number"] == 41
    return original

  @pytest.mark.asyncio
  async def test_exposes_the_exact_allocated_number_when_account_resolution_fails_before_the_reversal_insert(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, "5010", "1930")
    original = await self.series_b_original(session, s)

    async def lookup_failed(*args: Any, **kwargs: Any) -> Any:
      raise BookkeepingDatabaseError("resolve_account_ids", "account lookup failed")

    monkeypatch.setattr(engine, "_resolve_account_ids", lookup_failed)
    with pytest.raises(BookkeepingDatabaseError) as raised:
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    allocation = get_unused_voucher_allocation(raised.value)
    assert allocation is not None
    assert (allocation.fiscalPeriodId, allocation.voucherSeries, allocation.voucherNumber) == (str(s.fiscal_period_id), "B", 42)

  @pytest.mark.asyncio
  async def test_does_not_label_a_preserved_cancelled_reversal_header_as_an_unused_voucher(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, "5010", "1930")
    original = await self.series_b_original(session, s)

    async def failing(session: AsyncSession, entry_id: str, values: Any) -> None:
      raise pg_failure("line insert failed")

    monkeypatch.setattr(engine, "_insert_lines", failing)
    with pytest.raises(BookkeepingDatabaseError) as raised:
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert get_unused_voucher_allocation(raised.value) is None
    header = await row(session, "SELECT id, status, voucher_number FROM journal_entries WHERE reverses_id = :id", id=original["id"])
    # The header stays as cancelled evidence occupying B42; its lines were deleted.
    assert (header["status"], header["voucher_number"]) == ("cancelled", 42)
    assert await session.scalar(text("SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = :id"), {"id": header["id"]}) == 0


# ── reverseEntry: orphan reversal cleanup goes through the gated door ──────────────────────────────────────────────


class TestOrphanReversalCleanup:
  async def setup(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> tuple[Seeded, dict[str, Any], list[tuple[Any, ...]], list[str]]:
    s = await seeded(session, "5010", "1930")
    original = await post(session, s, [L("5010", 1000), L("1930", 0, 1000)], entry_date="2026-02-02", description="Hyra februari")
    doors: list[tuple[Any, ...]] = []
    real_door = engine.cancel_orphaned_entry

    async def door(session: AsyncSession, company_id: Any, user_id: Any, entry_id: str, **kwargs: Any) -> Any:
      doors.append((str(company_id), str(user_id), entry_id, kwargs.get("gap_explanation")))
      return await real_door(session, company_id, user_id, entry_id, **kwargs)

    monkeypatch.setattr(engine, "cancel_orphaned_entry", door)
    statuses: list[str] = []
    real_set = engine._set_status

    async def set_status(session: AsyncSession, entry_id: str, status: str, where: str = "") -> Any:
      statuses.append(status)
      return await real_set(session, entry_id, status, where)

    monkeypatch.setattr(engine, "_set_status", set_status)
    return s, original, doors, statuses

  @pytest.mark.asyncio
  async def test_cancels_the_orphaned_reversal_through_cancel_orphaned_entry_when_the_cas_loses(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, original, doors, statuses = await self.setup(session, monkeypatch)
    real = engine._entry_with_lines

    async def concurrent_reversal(session: AsyncSession, entry_id: str) -> Any:
      read = await real(session, entry_id)
      if entry_id == original["id"]:
        # A concurrent reversal won right after this read: the CAS on 'posted' will match nothing.
        await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
      return read

    monkeypatch.setattr(engine, "_entry_with_lines", concurrent_reversal)
    with pytest.raises(EntryAlreadyReversedError, match=re.compile("already reversed", re.I)):
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    orphan = await row(session, "SELECT id::text, status FROM journal_entries WHERE reverses_id = :id", id=original["id"])
    assert doors == [(str(s.company_id), str(s.user_id), orphan["id"], None)]
    assert orphan["status"] == "cancelled"
    assert "cancelled" not in statuses

  @pytest.mark.asyncio
  async def test_cancels_through_cancel_orphaned_entry_when_posting_the_reversal_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, original, doors, statuses = await self.setup(session, monkeypatch)
    real_set = engine._set_status

    async def post_fails(session: AsyncSession, entry_id: str, status: str, where: str = "") -> Any:
      statuses.append(status)
      if status == "posted":
        return pg_failure("post failed")
      return await real_set(session, entry_id, status, where)

    monkeypatch.setattr(engine, "_set_status", post_fails)
    with pytest.raises(BookkeepingDatabaseError):
      await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    orphan = await row(session, "SELECT id::text, status FROM journal_entries WHERE reverses_id = :id", id=original["id"])
    assert doors == [(str(s.company_id), str(s.user_id), orphan["id"], None)]
    assert orphan["status"] == "cancelled"
    assert "cancelled" not in statuses


# ── cancelOrphanedEntry ─────────────────────────────────────────────────────────────────────────────────────────────


class TestCancelOrphanedEntry:
  @pytest.mark.asyncio
  async def test_calls_the_gated_rpc_with_the_actor_and_the_optional_gap_explanation(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def rpc(session: AsyncSession, *args: Any) -> dict[str, Any]:
      calls.append(args)
      return {"cancelled": True}

    monkeypatch.setattr(journal_rpc, "cancel_orphaned_entry", rpc)
    result = await engine.cancel_orphaned_entry(session, "company-1", "user-1", "je-1", gap_explanation="Automatiskt makulerad: test")
    assert result is None
    assert calls == [("company-1", "je-1", "user-1", "Automatiskt makulerad: test")]

  @pytest.mark.asyncio
  async def test_returns_the_refusal_instead_of_throwing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*args: Any) -> Any:
      raise journal_rpc.RpcError("was not posted within the last 15 minutes", "55000")

    monkeypatch.setattr(journal_rpc, "cancel_orphaned_entry", refused)
    assert await engine.cancel_orphaned_entry(session, "company-1", "user-1", "je-1") == {
      "message": "was not posted within the last 15 minutes",
      "code": "55000",
    }

  @pytest.mark.asyncio
  async def test_never_throws_when_the_client_rejects(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def blip(*args: Any) -> Any:
      raise ConnectionError("network blip")

    monkeypatch.setattr(journal_rpc, "cancel_orphaned_entry", blip)
    assert await engine.cancel_orphaned_entry(session, "company-1", "user-1", "je-1") == {"message": "network blip"}


# ── reverseEntry: storno guard ──────────────────────────────────────────────────────────────────────────────────────


class TestStornoGuard:
  @pytest.mark.asyncio
  async def test_throws_cannot_reverse_storno_for_source_type_storno(self, session: AsyncSession) -> None:
    s = await seeded(session, "5010", "1930")
    original = await post(session, s, RENT, entry_date="2026-11-15", description="Hyra november")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    with pytest.raises(CannotReverseStornoError):
      await engine.reverse_entry(session, s.company_id, s.user_id, storno["id"])

  @pytest.mark.asyncio
  async def test_reverses_a_correction_entry_like_any_regular_verifikat(self, session: AsyncSession) -> None:
    s = await seeded(session, "5010", "1930")
    root = await post(session, s, RENT, entry_date="2026-11-15", description="Hyra november")
    correction = await post(session, s, RENT, entry_date="2026-11-15", description="Rättelse: Hyra november", source_type="correction")
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :p WHERE id = :id"), {"p": root["id"], "id": correction["id"]})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, correction["id"])
    assert (storno["source_type"], storno["reverses_id"], storno["description"]) == ("storno", correction["id"], "Makulering: Rättelse: Hyra november")


# ── reverseEntry: bank transaction unlink ───────────────────────────────────────────────────────────────────────────


class TestBankTransactionUnlink:
  """After a reversal the booked bank transaction returns to Att bokföra (is_business IS NULL): the pointer rows
  through release_reversed_entry_transactions, the junction-linked rows (bulk-booked, residual, 1:N splits) by the
  engine. A row still anchored elsewhere stays booked."""

  async def setup(self, session: AsyncSession) -> tuple[Seeded, dict[str, Any], dict[str, Any]]:
    s = await seeded(session, "1930", "2350")
    # The bank rows are outflows (negative amounts): the anchor guard needs a credit on the settlement account 1930.
    original = await post(session, s, [L("2350", 1000), L("1930", 0, 1000)], entry_date="2026-02-02", description="ALMI AB - Innovationslån")
    other = await post(session, s, [L("2350", 500), L("1930", 0, 500)], entry_date="2026-02-03", description="Annan")
    return s, original, other

  async def tx(self, session: AsyncSession, s: Seeded, amount: int = -100, journal_entry_id: Any = None) -> str:
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=amount, journal_entry_id=journal_entry_id)
    await session.execute(text("UPDATE transactions SET is_business = true, category = 'business_expense' WHERE id = :id"), {"id": tx})
    return str(tx)

  async def link(self, session: AsyncSession, s: Seeded, tx: str, entry: dict[str, Any], amount: Any, role: str = "bank_line") -> None:
    await session.execute(
      text(
        "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)"
        + " VALUES (:u, :c, CAST(:t AS uuid), CAST(:e AS uuid), :a, :r)"
      ),
      {"u": s.user_id, "c": s.company_id, "t": tx, "e": entry["id"], "a": amount, "r": role},
    )

  async def booked(self, session: AsyncSession, tx: str) -> tuple[Any, ...]:
    r = await row(session, "SELECT journal_entry_id::text AS je, is_business, category FROM transactions WHERE id = CAST(:id AS uuid)", id=tx)
    return (r["je"], r["is_business"], r["category"])

  async def links(self, session: AsyncSession, tx: str) -> list[str]:
    return [
      r["je"]
      for r in await rows(
        session, "SELECT journal_entry_id::text AS je FROM transaction_voucher_links WHERE transaction_id = CAST(:t AS uuid) ORDER BY 1", t=tx
      )
    ]

  @pytest.mark.asyncio
  async def test_resets_journal_entry_id_is_business_and_category_so_the_row_returns_to_att_bokfora(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, original, _ = await self.setup(session)
    tx = await self.tx(session, s, journal_entry_id=original["id"])
    calls: list[tuple[str, str]] = []
    real = banking.release_reversed_entry_transactions

    async def release(session: AsyncSession, company_id: Any, entry_id: Any) -> Any:
      calls.append((str(company_id), str(entry_id)))
      return await real(session, company_id, entry_id)

    monkeypatch.setattr(banking, "release_reversed_entry_transactions", release)
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"
    assert calls == [(str(s.company_id), original["id"])]
    assert await self.booked(session, tx) == (None, None, None)

  @pytest.mark.asyncio
  async def test_deletes_voucher_links_and_releases_bulk_booked_rows_with_no_anchor_left(self, session: AsyncSession) -> None:
    s, original, other = await self.setup(session)
    a, b, c = await self.tx(session, s), await self.tx(session, s), await self.tx(session, s)
    for tx in (a, b, c):
      await self.link(session, s, tx, original, -100)
    # tx-c is still anchored to another verifikat for its whole amount.
    await self.link(session, s, c, other, -100)
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert await self.links(session, a) == []
    assert await self.links(session, b) == []
    assert await self.links(session, c) == [other["id"]]
    assert await self.booked(session, a) == (None, None, None)
    assert await self.booked(session, b) == (None, None, None)
    assert await self.booked(session, c) == (None, True, "business_expense")

  @pytest.mark.asyncio
  async def test_leaves_the_rows_alone_when_every_junction_linked_row_is_still_anchored_elsewhere(self, session: AsyncSession) -> None:
    s, original, other = await self.setup(session)
    a = await self.tx(session, s)
    await self.link(session, s, a, original, -100)
    await self.link(session, s, a, other, -100)
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert await self.links(session, a) == [other["id"]]
    assert await self.booked(session, a) == (None, True, "business_expense")

  @pytest.mark.asyncio
  async def test_releases_a_1_n_split_whole_when_one_of_its_verifikat_is_reversed_surviving_slices_dropped(self, session: AsyncSession) -> None:
    s, original, other = await self.setup(session)
    split = await self.tx(session, s, amount=-800)
    await self.link(session, s, split, original, -500)
    await self.link(session, s, split, other, -300)
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert await self.links(session, split) == []
    assert await self.booked(session, split) == (None, None, None)

  @pytest.mark.asyncio
  async def test_keeps_a_row_whose_surviving_slices_still_sum_to_its_amount_or_that_carries_a_non_bank_line_anchor(self, session: AsyncSession) -> None:
    s, original, other = await self.setup(session)
    full = await self.tx(session, s, amount=-800)
    residual = await self.tx(session, s, amount=-1010)
    await self.link(session, s, full, original, -100)
    await self.link(session, s, full, other, -800)
    await self.link(session, s, residual, original, -1000)
    await self.link(session, s, residual, other, -10, role="other")
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert await self.links(session, full) == [other["id"]]
    assert await self.links(session, residual) == [other["id"]]
    assert await self.booked(session, full) == (None, True, "business_expense")
    assert await self.booked(session, residual) == (None, True, "business_expense")

  @pytest.mark.asyncio
  async def test_runs_the_release_rpc_before_the_junction_cleanup_and_the_storno_still_completes_when_the_rpc_fails(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, original, _ = await self.setup(session)
    tx = await self.tx(session, s, journal_entry_id=original["id"])
    order: list[str] = []

    async def boom(*args: Any) -> Any:
      order.append("release")
      raise pg_failure("boom")

    real_best_effort = engine._best_effort

    async def best_effort(session: AsyncSession, message: str, *args: Any, **kwargs: Any) -> Any:
      order.append(message)
      return await real_best_effort(session, message, *args, **kwargs)

    monkeypatch.setattr(banking, "release_reversed_entry_transactions", boom)
    monkeypatch.setattr(engine, "_best_effort", best_effort)
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"
    assert order == ["release", "failed to read voucher links of reversed entry"]
    assert await self.booked(session, tx) == (original["id"], True, "business_expense")


# ── reverseEntry: opening balance unlink ────────────────────────────────────────────────────────────────────────────


class TestOpeningBalanceUnlink:
  async def setup(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, source_type: str) -> tuple[Seeded, dict[str, Any], list[str]]:
    s = await seeded(session, "1930", "2350")
    original = await post(
      session, s, [L("1930", 1000), L("2350", 0, 1000)], entry_date="2026-01-01", description="Ingående balanser från SIE-import", source_type=source_type
    )
    if source_type == "opening_balance":
      await session.execute(
        text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :fp"),
        {"e": original["id"], "fp": s.fiscal_period_id},
      )
    messages: list[str] = []
    real = engine._best_effort

    async def best_effort(session: AsyncSession, message: str, *args: Any, **kwargs: Any) -> Any:
      messages.append(message)
      return await real(session, message, *args, **kwargs)

    monkeypatch.setattr(engine, "_best_effort", best_effort)
    return s, original, messages

  @pytest.mark.asyncio
  async def test_clears_the_period_ib_link_flag_before_pointer_for_an_opening_balance_entry(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, original, messages = await self.setup(session, monkeypatch, "opening_balance")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"
    period = await row(session, "SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :fp", fp=s.fiscal_period_id)
    assert (period["opening_balance_entry_id"], period["opening_balances_set"]) == (None, False)
    ib = [m for m in messages if "opening" in m]
    assert ib == ["failed to clear opening_balances_set on reversed IB period", "failed to unlink reversed opening balance entry from period"]

  @pytest.mark.asyncio
  async def test_leaves_fiscal_periods_untouched_for_a_non_opening_balance_entry(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, original, messages = await self.setup(session, monkeypatch, "manual")
    before = await row(session, "SELECT opening_balance_entry_id, opening_balances_set, updated_at FROM fiscal_periods WHERE id = :fp", fp=s.fiscal_period_id)
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    after = await row(session, "SELECT opening_balance_entry_id, opening_balances_set, updated_at FROM fiscal_periods WHERE id = :fp", fp=s.fiscal_period_id)
    assert after == before
    assert not [m for m in messages if "opening" in m]


# ── reverseEntry: depreciation schedule release ────────────────────────────────────────────────────────────────────


class TestDepreciationScheduleRelease:
  async def setup(self, session: AsyncSession, source_type: str) -> tuple[Seeded, dict[str, Any], str]:
    s = await seeded(session, "7832", "1229")
    original = await post(
      session,
      s,
      [L("7832", 2059), L("1229", 0, 2059)],
      entry_date="2026-08-31",
      description="Planenlig avskrivning 2025/26: Dator",
      source_type=source_type,
      voucher_series="I",
    )
    asset = await session.scalar(
      text("""
        INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months, bas_asset_account,
                            bas_accumulated_account, bas_expense_account)
        VALUES (:u, :c, 'Dator', 'computer', '2025-09-01', 10000, 60, '1220', '1229', '7832') RETURNING id
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    schedule = await session.scalar(
      text("""
        INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
        VALUES (:u, :c, :a, :fp, 2059, CAST(:e AS uuid), now()) RETURNING id::text
      """),
      {"u": s.user_id, "c": s.company_id, "a": asset, "fp": s.fiscal_period_id, "e": original["id"]},
    )
    return s, original, schedule

  async def schedule(self, session: AsyncSession, schedule_id: str) -> tuple[Any, bool]:
    r = await row(
      session, "SELECT journal_entry_id::text AS je, posted_at IS NOT NULL AS posted FROM depreciation_schedules WHERE id = CAST(:id AS uuid)", id=schedule_id
    )
    return r["je"], r["posted"]

  @pytest.mark.asyncio
  async def test_releases_the_schedule_row_linked_to_a_reversed_year_end_voucher(self, session: AsyncSession) -> None:
    s, original, schedule = await self.setup(session, "year_end")
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"
    assert await self.schedule(session, schedule) == (None, False)

  @pytest.mark.asyncio
  async def test_does_not_touch_depreciation_schedules_for_other_source_types(self, session: AsyncSession) -> None:
    s, original, schedule = await self.setup(session, "manual")
    await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert await self.schedule(session, schedule) == (original["id"], True)

  @pytest.mark.asyncio
  async def test_still_returns_the_posted_storno_when_the_release_write_fails(self, session: AsyncSession) -> None:
    s, original, schedule = await self.setup(session, "year_end")
    # The release write refused by the database (a trigger of this test's own, rolled back with it).
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_schedule_release() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Cannot modify a posted depreciation schedule' USING ERRCODE = '23514'; END $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER zz_refuse_release BEFORE UPDATE ON depreciation_schedules FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_schedule_release()")
    )
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, original["id"])
    assert storno["status"] == "posted"
    assert await self.schedule(session, schedule) == (original["id"], True)
