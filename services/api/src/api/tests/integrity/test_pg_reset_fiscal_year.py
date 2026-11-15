"""Port of tests/pg/reset-fiscal-year.pg.test.ts: the fiscal-year reset RPCs (migration 20260825150000, next-year
dependency narrowed in 20260904163000).

Pins: the actor gate (the service path's p_user_id, owner/admin only), every eligibility guard (locked, closed, company
lock date, year-end state, next-year dependency, VAT declared evidence, ROT/RUT reliance, cross-year rättelse/storno
references), the typed-confirmation mismatch, the happy path (all source types and statuses deleted, documents
DETACHED never deleted, sie_imports flipped to undone, dimension registry lockstep, voucher_sequences reset,
RESET_SNAPSHOT content archive), and the all-or-nothing rollback when an entry is referenced by another record
(RESTRICT FK).

reset_fiscal_year, get_fiscal_year_reset_eligibility and their helper fiscal_year_reset_snapshot are python_service
RPCs that delete journal entries, so they move to bookkeeping with lib/core/bookkeeping/fiscal-year-reset.ts (only
api.bookkeeping.engine writes journal tables; DECISIONS 2026-11-15) and every case waits for that port (needs_stub).
Accounted's runAsServiceRole is the trusted server path: no user in the session, the actor passed as user_id.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import get_fiscal_year_reset_eligibility, reset_fiscal_year
from api.tests.fixtures.pg import (
  Seeded,
  commit_checks,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_user,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.needs_stub("api.bookkeeping.service.reset_fiscal_year"),
  pytest.mark.needs_stub("api.bookkeeping.service.get_fiscal_year_reset_eligibility"),
]


async def call_reset(session: AsyncSession, company_id: UUID, period_id: UUID, confirmed_name: str | None, actor: UUID | None) -> dict[str, Any]:
  return await reset_fiscal_year(session, company_id, period_id, confirmed_name, actor)


async def call_eligibility(session: AsyncSession, company_id: UUID, period_id: UUID, actor: UUID | None) -> dict[str, Any]:
  return await get_fiscal_year_reset_eligibility(session, company_id, period_id, actor)


async def insert_posted_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  fiscal_period_id: UUID | None = None,
  source_type: str = "manual",
  voucher_number: int = 1,
  entry_date: date = date(2026, 6, 1),
) -> UUID:
  """Post an entry (any source_type) with balanced lines: a legacy-import draft, its lines, then draft -> posted."""
  entry_id = await insert_draft_journal_entry(
    session,
    seeded,
    fiscal_period_id=fiscal_period_id,
    source_type=source_type,
    legacy_import=True,
    voucher_number=voucher_number,
    entry_date=entry_date,
  )
  await insert_balanced_lines(session, entry_id, 1000)
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)
  return entry_id


async def entry_count(session: AsyncSession, company_id: UUID, period_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND fiscal_period_id = :fp", c=company_id, fp=period_id)


def blocker_codes(result: dict[str, Any]) -> list[str]:
  return [blocker["code"] for blocker in result.get("blockers") or []]


def assert_ineligible(result: dict[str, Any], code: str) -> None:
  assert result["ok"] is False
  assert result["code"] == "FISCAL_YEAR_RESET_INELIGIBLE"
  assert code in blocker_codes(result)


async def next_year(session: AsyncSession, seeded: Seeded, *, is_closed: bool = False) -> UUID:
  return await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), is_closed=is_closed
  )


class TestResetFiscalYearActorGate:
  async def test_refuses_without_an_authorising_identity(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", None)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_FORBIDDEN")

  async def test_refuses_a_plain_member(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member_id, "member")

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", member_id)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_FORBIDDEN")

  async def test_refuses_an_owner_of_a_different_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", other.user_id)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_FORBIDDEN")


class TestGetFiscalYearResetEligibility:
  async def test_reports_a_clean_open_year_as_eligible_with_correct_counts(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded, source_type="import")
    await insert_posted_entry(session, seeded, source_type="manual", voucher_number=2)

    result = await call_eligibility(session, seeded.company_id, seeded.fiscal_period_id, seeded.user_id)
    assert result["ok"] is True
    assert result["eligible"] is True
    assert result["blockers"] == []
    assert result["counts"]["vouchers"] == 2

  async def test_returns_not_found_for_a_period_of_another_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)

    result = await call_eligibility(session, a.company_id, b.fiscal_period_id, a.user_id)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_NOT_FOUND")


class TestResetFiscalYearEligibilityGuards:
  async def test_refuses_a_locked_year_and_leaves_it_untouched(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seeded.fiscal_period_id})

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "period_locked")
    assert await entry_count(session, seeded.company_id, seeded.fiscal_period_id) == 1

  async def test_refuses_a_closed_year(self, session: AsyncSession) -> None:
    seeded = await seed_company(session, is_closed=True)

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "period_closed")

  async def test_refuses_when_the_company_lock_date_covers_any_part_of_the_year(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-03-31')"),
      {"u": seeded.user_id, "c": seeded.company_id},
    )

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "company_lock_date")

  async def test_refuses_a_year_with_an_executed_year_end_closing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    closing_id = await insert_posted_entry(session, seeded, source_type="year_end")
    await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :id"), {"e": closing_id, "id": seeded.fiscal_period_id})

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "year_end_state")

  async def test_refuses_when_a_later_year_is_finalised_on_top_of_this_one_closed(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    next_id = await next_year(session, seeded, is_closed=True)
    await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :p WHERE id = :id"), {"p": seeded.fiscal_period_id, "id": next_id})

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "next_year_dependency")

  async def test_refuses_when_a_later_year_has_its_own_closing_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    next_id = await next_year(session, seeded)
    next_closing_id = await insert_posted_entry(session, seeded, fiscal_period_id=next_id, source_type="year_end", entry_date=date(2027, 12, 31))
    await session.execute(
      text("UPDATE fiscal_periods SET previous_period_id = :p, closing_entry_id = :e WHERE id = :id"),
      {"p": seeded.fiscal_period_id, "e": next_closing_id, "id": next_id},
    )

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "next_year_dependency")

  async def test_does_not_treat_the_later_years_own_opening_balances_as_a_dependency(self, session: AsyncSession) -> None:
    # The backfill shape: the first imported year carries its own IB (from the SIE file's #IB, or resynced from the
    # backfilled year's #UB). Its IB is a verifikat of its own and survives the reset untouched; the preview
    # discloses it instead of refusing.
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded, source_type="import")
    next_id = await next_year(session, seeded)
    next_ib_id = await insert_posted_entry(session, seeded, fiscal_period_id=next_id, source_type="opening_balance", entry_date=date(2027, 1, 1))
    await session.execute(
      text("UPDATE fiscal_periods SET previous_period_id = :p, opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :id"),
      {"p": seeded.fiscal_period_id, "e": next_ib_id, "id": next_id},
    )

    eligibility = await call_eligibility(session, seeded.company_id, seeded.fiscal_period_id, seeded.user_id)
    assert eligibility["ok"] is True
    assert eligibility["eligible"] is True
    assert eligibility["blockers"] == []
    assert eligibility["next_period"] == {"id": str(next_id), "name": "2027", "has_opening_balances": True}

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert result["ok"] is True
    assert result["deleted"] == 1

    assert await entry_count(session, seeded.company_id, next_id) == 1
    row = (
      await session.execute(text("SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :id"), {"id": next_id})
    ).one()
    assert (row.opening_balance_entry_id, row.opening_balances_set) == (next_ib_id, True)

  async def test_allows_a_later_year_that_carries_no_dependency_yet(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded)
    next_id = await next_year(session, seeded)
    await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :p WHERE id = :id"), {"p": seeded.fiscal_period_id, "id": next_id})

    eligibility = await call_eligibility(session, seeded.company_id, seeded.fiscal_period_id, seeded.user_id)
    assert eligibility["ok"] is True
    assert eligibility["eligible"] is True
    assert eligibility["next_period"] == {"id": str(next_id), "name": "2027", "has_opening_balances": False}

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert result["ok"] is True
    assert result["deleted"] == 1

  async def test_refuses_a_year_with_a_booked_momsdeklaration_vat_settlement(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded, source_type="vat_settlement")

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "vat_declared")

  async def test_refuses_when_an_entry_in_another_year_corrects_an_entry_in_this_year(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    target_id = await insert_posted_entry(session, seeded)
    next_id = await next_year(session, seeded)
    # A draft in 2027 correcting a 2026 entry: deleting the target would fire the FK's ON DELETE SET NULL as an UPDATE
    # on the referrer, which either trips the immutability trigger (posted) or silently severs the chain (draft). Both
    # must be refused up front.
    referrer_id = await insert_draft_journal_entry(
      session, seeded, fiscal_period_id=next_id, source_type="manual", voucher_number=0, entry_date=date(2027, 3, 15)
    )
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :t WHERE id = :id"), {"t": target_id, "id": referrer_id})

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "cross_year_reference")
    assert await entry_count(session, seeded.company_id, seeded.fiscal_period_id) == 1

  async def test_refuses_when_a_filed_rot_rut_payout_request_relies_on_the_year(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    settlement_id = await insert_posted_entry(session, seeded)
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_requests
          (company_id, user_id, deduction_type, name, status, requested_total, file_name, settlement_journal_entry_id, submitted_at)
        VALUES (:c, :u, 'rot', 'Begaran 1', 'submitted', 12500, 'begaran.xml', :e, now())
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "e": settlement_id},
    )

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "2026", seeded.user_id)
    assert_ineligible(result, "rot_rut_state")
    assert await entry_count(session, seeded.company_id, seeded.fiscal_period_id) == 1


class TestResetFiscalYearTypedConfirmation:
  async def test_refuses_a_wrong_name_and_deletes_nothing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_entry(session, seeded)

    result = await call_reset(session, seeded.company_id, seeded.fiscal_period_id, "fel namn", seeded.user_id)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH")
    assert await entry_count(session, seeded.company_id, seeded.fiscal_period_id) == 1


class TestResetFiscalYearHappyPath:
  async def test_deletes_all_statuses_and_source_types_detaches_documents_resets_state(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    company_id, user_id, period_id = seeded.company_id, seeded.user_id, seeded.fiscal_period_id

    imported_id = await insert_posted_entry(session, seeded, source_type="import", voucher_number=1)
    await insert_posted_entry(session, seeded, source_type="manual", voucher_number=2)
    # A draft too: the reset covers every status, not just posted.
    await insert_draft_journal_entry(session, seeded, source_type="manual", voucher_number=0)

    # A linked document: must survive the reset, detached (BFL 7 kap).
    doc_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, journal_entry_id)
        VALUES (:id, :u, :c, 'test/reset.pdf', 'reset.pdf', :sha, :je)
      """),
      {"id": doc_id, "u": user_id, "c": company_id, "sha": f"hash-{doc_id}", "je": imported_id},
    )

    # A completed SIE import on the year: must flip to 'undone'.
    import_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO sie_imports
          (id, user_id, company_id, filename, file_hash, sie_type, accounts_count, transactions_count, status, fiscal_period_id, imported_at)
        VALUES (:id, :u, :c, 'reset-test.se', :hash, 4, 0, 1, 'completed', :fp, now())
      """),
      {"id": import_id, "u": user_id, "c": company_id, "hash": f"hash-{import_id}", "fp": period_id},
    )

    # A voucher sequence with a nonzero cursor: must reset to 0.
    await session.execute(
      text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :fp, 'A', 2)"),
      {"u": user_id, "c": company_id, "fp": period_id},
    )

    # A dimension + value the import introduced: registry lockstep (mirrors undo_sie_import) must remove them once
    # nothing references them, since undo_sie_import can never run for an import the reset marked undone.
    dim_id = uuid4()
    await session.execute(
      text("INSERT INTO dimensions (id, company_id, sie_dim_no, name, created_by_import_id) VALUES (:id, :c, 7, 'Projekt (import)', :i)"),
      {"id": dim_id, "c": company_id, "i": import_id},
    )
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, created_by_import_id) VALUES (:c, :d, 'P1', 'Testprojekt', :i)"),
      {"c": company_id, "d": dim_id, "i": import_id},
    )

    result = await call_reset(session, company_id, period_id, "2026", user_id)
    assert result["ok"] is True
    assert result["deleted"] == 3
    assert result["detached_documents"] == 1
    assert result["period_name"] == "2026"

    assert await entry_count(session, company_id, period_id) == 0

    doc_rows = (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = :id"), {"id": doc_id})).all()
    assert len(doc_rows) == 1
    assert doc_rows[0].journal_entry_id is None

    assert await scalar(session, "SELECT status FROM sie_imports WHERE id = :id", id=import_id) == "undone"

    assert (
      await scalar(
        session,
        "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'",
        c=company_id,
        fp=period_id,
      )
      == 0
    )

    # Behandlingshistorik: the summary row exists.
    summaries = await scalar(
      session,
      "SELECT count(*) FROM audit_log WHERE company_id = :c AND record_id = :r AND description LIKE 'Fiscal year reset%'",
      c=company_id,
      r=period_id,
    )
    assert summaries == 1

    # Räkenskapsinformation archive: one company-scoped RESET_SNAPSHOT row per deleted verifikat, with the full lines
    # (accounts + amounts).
    snapshots = list(
      (
        await session.execute(
          text("SELECT old_state FROM audit_log WHERE company_id = :c AND action = 'RESET_SNAPSHOT' AND table_name = 'journal_entries'"),
          {"c": company_id},
        )
      ).scalars()
    )
    assert len(snapshots) == 3
    with_lines = [state for state in snapshots if isinstance(state.get("lines"), list) and len(state["lines"]) > 0]
    assert len(with_lines) >= 2
    assert {"account_number", "debit_amount", "credit_amount"} <= set(with_lines[0]["lines"][0])

    # Dimension registry lockstep: the import-created dimension and value are gone (nothing references them).
    assert (await session.execute(text("SELECT id FROM dimensions WHERE id = :id"), {"id": dim_id})).all() == []
    assert (await session.execute(text("SELECT id FROM dimension_values WHERE dimension_id = :id"), {"id": dim_id})).all() == []


class TestResetFiscalYearLinkedEntriesRollBackEverything:
  async def test_refuses_when_an_entry_is_referenced_by_a_restrict_fk_and_leaves_all_state_intact(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    company_id, user_id, period_id = seeded.company_id, seeded.user_id, seeded.fiscal_period_id
    free_id = await insert_posted_entry(session, seeded, voucher_number=1)
    linked_id = await insert_posted_entry(session, seeded, voucher_number=2)

    # Reference the second entry from a depreciation schedule (ON DELETE RESTRICT), the smallest seedable RESTRICT link.
    asset_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO assets
          (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
           bas_asset_account, bas_accumulated_account, bas_expense_account)
        VALUES (:id, :u, :c, 'Test asset', 'equipment', '2026-01-15', 10000, 60, '1220', '1229', '7832')
      """),
      {"id": asset_id, "u": user_id, "c": company_id},
    )
    await session.execute(
      text("""
        INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
        VALUES (:u, :c, :a, :fp, 1000, :je, now())
      """),
      {"u": user_id, "c": company_id, "a": asset_id, "fp": period_id, "je": linked_id},
    )

    # A document on the FREE entry: must still be attached after the failed reset (all-or-nothing).
    doc_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, journal_entry_id)
        VALUES (:id, :u, :c, 'test/rollback.pdf', 'rollback.pdf', :sha, :je)
      """),
      {"id": doc_id, "u": user_id, "c": company_id, "sha": f"hash-{doc_id}", "je": free_id},
    )

    result = await call_reset(session, company_id, period_id, "2026", user_id)
    assert (result["ok"], result["code"]) == (False, "FISCAL_YEAR_RESET_LINKED_ENTRIES")

    # Nothing was deleted or detached.
    assert await entry_count(session, company_id, period_id) == 2
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=doc_id) == free_id
