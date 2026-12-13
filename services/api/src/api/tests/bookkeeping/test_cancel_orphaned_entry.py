"""Port of src/lib/bookkeeping/__tests__/cancel-orphaned-entry.test.ts (10 cases).

The gap explanation is written to the real voucher_gap_explanations table (the TS asserted the payload on a mocked
client; here the stored row is read back). The engine's reverseEntry and cancelOrphanedEntry are replaced as the TS
mocked them. The TS's RLS refusal (42501) is a foreign-key refusal here: there is no RLS, and any non-23505 failure
takes the same path."""

from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry, record_voucher_gap_explanation, reverse_orphaned_journal_entry
from api.bookkeeping.service import UnusedVoucherAllocation, with_unused_voucher_allocation
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GAP_COLUMNS = ("company_id", "user_id", "fiscal_period_id", "voucher_series", "gap_start", "gap_end", "explanation")


async def _gaps(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  rows = await session.execute(
    text(f"SELECT {', '.join(f'{c}::text AS {c}' for c in GAP_COLUMNS)} FROM voucher_gap_explanations WHERE company_id = :c ORDER BY gap_start"),
    {"c": s.company_id},
  )
  return [dict(row) for row in rows.mappings().all()]


def _expected(s: Seeded, series: str, number: int, explanation: str) -> dict[str, Any]:
  return {
    "company_id": str(s.company_id),
    "user_id": str(s.user_id),
    "fiscal_period_id": str(s.fiscal_period_id),
    "voucher_series": series,
    "gap_start": str(number),
    "gap_end": str(number),
    "explanation": explanation,
  }


async def _record(session: Any, s: Seeded, **overrides: Any) -> bool:
  params: dict[str, Any] = {
    "company_id": s.company_id,
    "user_id": s.user_id,
    "fiscal_period_id": str(s.fiscal_period_id),
    "voucher_series": "A",
    "voucher_number": 9,
    "explanation": "x",
    **overrides,
  }
  return await record_voucher_gap_explanation(session, **params)


class TestRecordVoucherGapExplanation:
  async def test_writes_exactly_the_real_not_null_columns_with_the_single_voucher_as_a_closed_gap_range(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ok = await _record(session, s, voucher_series="B", voucher_number=66, explanation="Automatiskt makulerad: test")
    assert ok is True
    gaps = await _gaps(session, s)
    # The whole row, exhaustively: the readers key on series:gap_start:gap_end, so both bounds are the stranded number.
    assert gaps == [_expected(s, "B", 66, "Automatiskt makulerad: test")]
    assert gaps[0]["gap_start"] == gaps[0]["gap_end"]

  async def test_reports_failure_when_the_insert_errors(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ok = await _record(session, s, fiscal_period_id=str(uuid4()))  # no such period: the insert is refused
    assert ok is False
    # The refusal stayed inside its savepoint: the caller's transaction is still usable.
    assert await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c", c=s.company_id) == 0

  async def test_treats_a_duplicate_key_conflict_as_already_documented(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await _record(session, s, explanation="manuell förklaring") is True
    assert await _record(session, s, explanation="x") is True
    # The stored explanation (possibly a human's) wins.
    assert await _gaps(session, s) == [_expected(s, "A", 9, "manuell förklaring")]

  async def test_never_throws_when_the_client_rejects_unexpectedly(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("network blip")

    assert await _record(Broken(), s) is False


class TestReverseOrphanedJournalEntry:
  async def test_routes_posted_orphan_compensation_through_engine_storno(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    calls = replace(monkeypatch, engine, "reverse_entry", returns={"id": "storno-1"})
    await reverse_orphaned_journal_entry(session, s.company_id, s.user_id, "je-1", "Manuell avstämning krävs.")
    assert calls.args == [(session, s.company_id, s.user_id, "je-1")]
    assert await _gaps(session, s) == []

  async def test_documents_only_the_exact_unused_reversal_voucher_exposed_by_the_engine(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    error = with_unused_voucher_allocation(
      RuntimeError("account lookup failed"), UnusedVoucherAllocation(fiscalPeriodId=str(s.fiscal_period_id), voucherSeries="B", voucherNumber=67)
    )
    replace(monkeypatch, engine, "reverse_entry", raises=error)
    await reverse_orphaned_journal_entry(session, s.company_id, s.user_id, "je-1", "Manuell avstämning krävs.")
    assert await _gaps(session, s) == [_expected(s, "B", 67, "Manuell avstämning krävs.")]

  async def test_does_not_mislabel_the_original_posted_voucher_when_storno_failure_has_no_unused_allocation(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    replace(monkeypatch, engine, "reverse_entry", raises=RuntimeError("period locked"))
    await reverse_orphaned_journal_entry(session, s.company_id, s.user_id, "je-1", "Manuell avstämning krävs.")
    assert await _gaps(session, s) == []


RETURNS_CANCELLED = behind_pin("files", "src/lib/bookkeeping/cancel-orphaned-entry.ts", "cancelOrphanedPaymentEntry returns whether the voucher was cancelled")


class TestCancelOrphanedPaymentEntry:
  # posted -> cancelled is gated in the database: the cancel and the gap explanation run in one transaction inside
  # the cancel_orphaned_entry door, reached through the engine helper.
  async def test_cancels_through_the_gated_engine_door_and_hands_it_the_gap_explanation(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    calls = replace(monkeypatch, engine, "cancel_orphaned_entry", returns=None)
    await cancel_orphaned_payment_entry(session, s.company_id, s.user_id, "je-1", "Automatiskt makulerad: test")
    assert calls.args == [(session, s.company_id, s.user_id, "je-1")]
    assert calls.kwargs == [{"gap_explanation": "Automatiskt makulerad: test"}]
    # No status flip or separate gap insert of its own: a direct UPDATE to cancelled is refused by the database, and
    # a separate insert reopened the crash window between the two writes.
    assert await _gaps(session, s) == []

  @RETURNS_CANCELLED
  async def test_never_throws_when_the_cleanup_is_refused(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "cancel_orphaned_entry", returns={"message": "was not posted within the last 15 minutes", "code": "55000"})
    assert await cancel_orphaned_payment_entry(session, uuid4(), uuid4(), "je-1", "x") is False

  @RETURNS_CANCELLED
  async def test_never_throws_even_when_the_helper_rejects_unexpectedly(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, engine, "cancel_orphaned_entry", raises=RuntimeError("network blip"))
    assert await cancel_orphaned_payment_entry(session, uuid4(), uuid4(), "je-1", "x") is False
