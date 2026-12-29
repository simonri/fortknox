"""Whether an SIE import of a year will be admitted (crm#1272; port of src/lib/import/__tests__/sie-admission.test.ts, 8
cases). The year and the rule are the real ones on real books; only what the rule cannot answer yet is replaced."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import job_admission
from api.sie.admission import NO_MATCHING_FISCAL_YEAR, check_sie_import_admission
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, seed_company
from api.tests.import_export.arcim import insert_sie_import
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR = {"start": "2026-01-01", "end": "2026-12-31"}


async def booked_opening(session: AsyncSession, s: Seeded) -> UUID:
  lines = (Line("1930", debit_amount=100), Line("2081", credit_amount=100))
  return await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 1, 1), source_type="opening_balance", lines=lines)


async def check(session: AsyncSession, s: Seeded, year: dict[str, str] = YEAR, *, ib: bool = True, **options: Any) -> dict[str, Any]:
  return await check_sie_import_admission(session, s.company_id, year, import_opening_balances=ib, **options)


async def test_reads_the_rule_for_the_existing_year(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await booked_opening(session, s)
  admission = await check(session, s)
  assert admission["fiscalYear"] == {"verdict": "match", "periodId": str(s.fiscal_period_id)}
  message = admission["refusal"].pop("message")
  assert admission["refusal"] == {"reason": "opening_balance", "entryId": str(entry_id), "voucher": "A1", "entryDate": "2026-01-01"}
  assert message.startswith("Räkenskapsåret 2026-01-01 till 2026-12-31 har redan en bokförd ingående balans (verifikation A1, 2026-01-01)")


async def test_admits_when_the_rule_answers_nothing(session: AsyncSession) -> None:
  s = await seed_company(session)
  await booked_opening(session, s)
  # The same year without the file's IB: nothing would be booked on top of the verifikat.
  assert (await check(session, s, ib=False))["refusal"] is None


async def test_checks_a_year_the_import_would_create_by_the_files_dates(session: AsyncSession) -> None:
  s = await seed_company(session)
  imported = await insert_sie_import(session, s.company_id, s.user_id, fiscal_year_start=date(2025, 1, 1), fiscal_year_end=date(2025, 12, 31))
  assert await check(session, s, {"start": "2025-01-01", "end": "2025-12-31"}) == {
    "fiscalYear": {"verdict": "create", "replacesEmptyPeriodId": None},
    "refusal": {"reason": "existing_import", "importId": imported},
  }


async def test_refuses_a_missing_year_when_none_may_be_created(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seed_company(session)
  monkeypatch.setattr(job_admission, "sie_import_admission_refusal", unread)
  admission = await check(session, s, {"start": "2025-01-01", "end": "2025-12-31"}, create_fiscal_period=False)
  assert admission == {"fiscalYear": {"verdict": "invalid", "message": NO_MATCHING_FISCAL_YEAR}, "refusal": None}


async def test_a_locked_year_answers_with_the_years_refusal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seed_company(session)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})
  monkeypatch.setattr(job_admission, "sie_import_admission_refusal", unread)
  admission = await check(session, s)
  assert (admission["fiscalYear"]["verdict"], admission["refusal"]) == ("conflict", None)


async def test_names_an_unfinished_import(session: AsyncSession) -> None:
  s = await seed_company(session)
  running = await insert_sie_import(session, s.company_id, s.user_id, status="pending", job_state="queued", job_phase="prepare")
  assert (await check(session, s))["refusal"] == {"reason": "unfinished_import", "importId": running}


async def test_a_reason_it_does_not_know_is_a_refusal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seed_company(session)

  async def something_new(*_args: Any) -> dict[str, Any]:
    return {"reason": "something_new"}

  monkeypatch.setattr(job_admission, "sie_import_admission_refusal", something_new)
  assert (await check(session, s))["refusal"] == {"reason": "existing_import", "importId": None}


async def test_raises_when_the_rule_cannot_be_read(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seed_company(session)

  async def denied(*_args: Any) -> None:
    raise RpcError("permission denied", "42501")

  monkeypatch.setattr(job_admission, "sie_import_admission_refusal", denied)
  with pytest.raises(RuntimeError, match="permission denied"):
    await check(session, s)


async def unread(*_args: Any) -> None:
  pytest.fail("the rule is read for a year already refused")
