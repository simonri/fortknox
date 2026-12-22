"""Port of src/lib/core/bookkeeping/__tests__/correct-entry-locked-year.tool.test.ts (2 cases): correct_entry on a
verifikat in a locked year, against the real lock triggers.

With in_first_open_period_when_locked (the person's correction doors) the storno and the corrected verifikat are posted
in the first open year, naming the original, and nothing is written to the original or its year. Without it the
correction is refused as before.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.service import EntryAlreadyReversedError, TargetPeriodLockedError
from api.bookkeeping.storno_service import correct_entry
from api.bookkeeping.storno_target import correction_date_in_first_open_period
from api.common.dates import today_iso_stockholm
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STORNO_SERVICE_HEAD = behind_pin(
  "files", "src/lib/core/bookkeeping/storno-service.ts", "correctEntry's target check and inFirstOpenPeriodWhenLocked (bookkeeping.delta.28)"
)
# The head signature, untyped: the port at the previous pin takes no in_first_open_period_when_locked.
head_correct_entry: Any = correct_entry

CORRECTED_LINES = [
  {"account_number": "5460", "debit_amount": 1250, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
]


@dataclass(frozen=True, slots=True)
class Locked:
  seeded: Seeded
  original_id: UUID


@pytest_asyncio.fixture
async def locked(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Locked:
  """A posted 2025 verifikat A4 in a year locked since; 2026 is open."""
  fake_engine_owner_stubs(monkeypatch)
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1930", "5460", "6110")
  fp_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  original = await insert_posted_journal_entry(
    session,
    s,
    fiscal_period_id=fp_2025,
    entry_date=date(2025, 11, 15),
    voucher_number=4,
    description="Kontorsmaterial",
    lines=(Line("6110", debit_amount=1250), Line("1930", credit_amount=1250)),
  )
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": fp_2025})
  return Locked(s, original)


def _subset(row: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
  return {key: str(row[key]) if isinstance(row[key], UUID) else row[key] for key in expected}


@STORNO_SERVICE_HEAD
async def test_posts_the_storno_and_the_corrected_verifikat_in_the_first_open_year_and_leaves_the_original_as_booked(
  session: AsyncSession, locked: Locked
) -> None:
  s, original_id = locked.seeded, str(locked.original_id)
  # Today held inside 2026 (the seeded open year), whenever the suite runs.
  expected_date, _ = correction_date_in_first_open_period(
    "2025-11-15",
    today_iso_stockholm(),
    None,
    [
      {"id": "fp-2025", "period_start": "2025-01-01", "period_end": "2025-12-31", "is_closed": False, "locked_at": "locked"},
      {"id": str(s.fiscal_period_id), "period_start": "2026-01-01", "period_end": "2026-12-31", "is_closed": False, "locked_at": None},
    ],
  )

  result = await head_correct_entry(session, s.company_id, s.user_id, original_id, CORRECTED_LINES, in_first_open_period_when_locked=True)

  reversal = {
    "status": "posted",
    "source_type": "storno",
    "reverses_id": original_id,
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": expected_date,
    "description": "Storno av verifikat A4 (2025-11-15): Kontorsmaterial",
  }
  assert _subset(result["reversal"], reversal) == reversal
  corrected = {
    "status": "posted",
    "source_type": "correction",
    "correction_of_id": original_id,
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": expected_date,
    "description": "Rättelse av verifikat A4 (2025-11-15): Kontorsmaterial",
  }
  assert _subset(result["corrected"], corrected) == corrected

  row = (await session.execute(text("SELECT status, reversed_by_id, entry_date::text FROM journal_entries WHERE id = :id"), {"id": original_id})).one()
  assert tuple(row) == ("posted", None, "2025-11-15")

  # Done once: a second correction or a storno of the original is refused.
  with pytest.raises(EntryAlreadyReversedError):
    await head_correct_entry(session, s.company_id, s.user_id, original_id, CORRECTED_LINES, in_first_open_period_when_locked=True)
  with pytest.raises(EntryAlreadyReversedError):
    await reverse_entry(session, s.company_id, s.user_id, original_id)


@STORNO_SERVICE_HEAD
async def test_refuses_without_the_option_and_writes_nothing(session: AsyncSession, locked: Locked) -> None:
  s = locked.seeded
  with pytest.raises(TargetPeriodLockedError):
    await correct_entry(session, s.company_id, s.user_id, str(locked.original_id), CORRECTED_LINES)
  count = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})).scalar_one()
  assert count == 1
