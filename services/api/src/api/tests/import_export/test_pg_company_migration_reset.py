"""Port of tests/pg/company-migration-reset.pg.test.ts: the owner's reset of a company whose first migration went wrong
(api.migration_providers.company_reset, the port of get_company_migration_reset_eligibility,
reset_company_for_migration, support_reset_company_for_migration and company_migration_reset_snapshot).

Accounted read the state after a reset inside the caller's rolled-back transaction; here the whole test is one.
'exposes only the two owner entry points to authenticated callers' is dropped under PLAN 4.1 step 4 (EXECUTE grants;
Fortknox has no database roles), and 'denies anon at call time' is a caller without a signed-in user.
"""

import json
from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.migration_providers.company_reset import (
  company_migration_reset_snapshot,
  get_company_migration_reset_eligibility,
  reset_company_for_migration,
  support_reset_company_for_migration,
)
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
  set_active_company,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REASON = "The first migration used the wrong fiscal periods."


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def row(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  return dict((await session.execute(text(sql), params)).mappings().one())


async def preview(session: AsyncSession, s: Seeded, *, user_id: UUID | None = None) -> dict[str, Any]:
  async with as_user(session, user_id or s.user_id):
    return await get_company_migration_reset_eligibility(session, s.company_id)


async def execute(
  session: AsyncSession,
  s: Seeded,
  *,
  user_id: UUID | None = None,
  name: str = "Test AB",
  reason: str = REASON,
  no_filings: bool = True,
  retained_archive: bool = True,
) -> dict[str, Any]:
  async with as_user(session, user_id or s.user_id):
    return await reset_company_for_migration(
      session, s.company_id, confirmed_name=name, reason=reason, confirm_no_filed_declarations=no_filings, confirm_retained_archive=retained_archive
    )


async def blockers(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  result = await preview(session, s)
  assert result["ok"] is True
  eligibility = result["eligibility"]
  assert eligibility["eligible"] is (eligibility["blockers"] == [])
  return eligibility["blockers"]


# ── The rows that block a reset ───────────────────────────────────────────────


async def settings(session: AsyncSession, s: Seeded, name: str, **columns: Any) -> None:
  values = {"user_id": s.user_id, "company_id": s.company_id, "company_name": name, **columns}
  await run(session, f"INSERT INTO company_settings ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})", **values)


async def skv_call(session: AsyncSession, s: Seeded, endpoint: str, period: str | None = None) -> None:
  await run(
    session,
    """INSERT INTO skatteverket_api_audit_log (company_id, user_id, endpoint, outcome, response_status, redovisningsperiod)
       VALUES (:c, :u, :e, 'ok', 200, :p)""",
    c=s.company_id,
    u=s.user_id,
    e=endpoint,
    p=period,
  )


async def skv_state(session: AsyncSession, s: Seeded, key: str, value: dict[str, str]) -> None:
  await run(
    session,
    "INSERT INTO extension_data (user_id, company_id, extension_id, key, value) VALUES (:u, :c, 'skatteverket', :k, to_jsonb(CAST(:v AS text)))",
    u=s.user_id,
    c=s.company_id,
    k=key,
    v=json.dumps(value),
  )


async def agi_awaiting_signature(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    """INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, status, individuppgifter)
       VALUES (:c, :u, 2026, 8, '<agd/>', 'pending_signature', CAST('[]' AS jsonb))""",
    c=s.company_id,
    u=s.user_id,
  )


async def rot_file(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    """INSERT INTO rot_rut_payout_requests (company_id, user_id, deduction_type, name, status, requested_total, file_name)
       VALUES (:c, :u, 'rot', 'TESTBEGARAN', 'generated', 1000, 'rot-begaran.xml')""",
    c=s.company_id,
    u=s.user_id,
  )


async def live_bank(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    "INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status) VALUES (:c, :u, 'enable_banking', 'Test Bank', 'active')",
    c=s.company_id,
    u=s.user_id,
  )


async def pending_bank_file(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    """INSERT INTO bank_file_imports (user_id, company_id, filename, file_hash, file_format, status)
       VALUES (:u, :c, 'pending.csv', :h, 'seb', 'pending')""",
    c=s.company_id,
    u=s.user_id,
    h=str(uuid4()),
  )


async def running_sie_job(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    """INSERT INTO sie_imports (user_id, company_id, filename, file_hash, sie_type, status, job_state, job_phase)
       VALUES (:u, :c, 'running.se', :h, 4, 'pending', 'running', 'vouchers')""",
    c=s.company_id,
    u=s.user_id,
    h=str(uuid4()),
  )


async def pending_connection(session: AsyncSession, s: Seeded, provider: str) -> None:
  await run(session, f"INSERT INTO {provider}_connections (company_id, user_id, status) VALUES (:c, :u, 'pending')", c=s.company_id, u=s.user_id)


async def tills(session: AsyncSession, s: Seeded, *venues: str) -> None:
  for venue in venues:
    await run(
      session,
      """INSERT INTO pos_connections (company_id, provider, provider_name, venue_ref, venue_name, connection_handle, sync_from)
         VALUES (:c, 'heynow', 'Heynow', :v, 'Restaurang Test', 'pos_' || md5(:v || CAST(CAST(:c AS uuid) AS text)) || 'abcdefgh', '2026-09-30')""",
      c=s.company_id,
      v=venue,
    )


async def queued_operation(session: AsyncSession, s: Seeded) -> None:
  await run(
    session,
    "INSERT INTO operations (company_id, user_id, operation_type, status) VALUES (:c, :u, 'imports.sie', 'queued')",
    c=s.company_id,
    u=s.user_id,
  )


async def created_days_ago(session: AsyncSession, s: Seeded, days: int) -> None:
  await run(session, "UPDATE companies SET created_at = now() - make_interval(days => :d) WHERE id = :c", c=s.company_id, d=days)


async def untouched(session: AsyncSession, s: Seeded, companies_before: int) -> None:
  assert await scalar(session, "SELECT archived_at FROM companies WHERE id = :c", c=s.company_id) is None
  assert await companies_of(session, s.user_id) == companies_before
  assert await scalar(session, "SELECT count(*) FROM company_migration_resets WHERE source_company_id = :c", c=s.company_id) == 0


async def companies_of(session: AsyncSession, user_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM companies WHERE created_by = :u", u=user_id)


async def rows_of(session: AsyncSession, company_id: UUID | str, tables: Sequence[str]) -> dict[str, int]:
  return {t: await scalar(session, f"SELECT count(*) FROM {t} WHERE company_id = :c", c=company_id) for t in tables}


class TestCompanyMigrationReset:
  @pytest.mark.parametrize(
    "signature",
    [
      "public.company_migration_reset_snapshot_before_20260818141018(uuid)",
      "public.company_migration_reset_snapshot_before_20260818143004(uuid)",
      "public.company_migration_reset_snapshot_before_20260818224000(uuid)",
      "public.company_migration_reset_snapshot_before_20260818231500(uuid)",
      "public.company_migration_reset_snapshot_before_20260826150000(uuid)",
      "public.company_migration_reset_snapshot_before_20260909100400(uuid)",
      "public.company_migration_reset_snapshot_before_sie_jobs(uuid)",
      "public.company_migration_reset_snapshot_before_20261011203600(uuid)",
      "public.reset_company_for_migration_before_20260909100400(uuid,text,text,boolean,boolean)",
      # The two of today are Python too.
      "public.company_migration_reset_snapshot(uuid)",
      "public.reset_company_for_migration(uuid,text,text,boolean,boolean)",
    ],
  )
  async def test_keeps_no_renamed_snapshot_or_reset_layer(self, session: AsyncSession, signature: str) -> None:
    assert await scalar(session, "SELECT to_regprocedure(:s) IS NULL", s=signature) is True

  async def test_denies_a_caller_without_a_user(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    forbidden = {"ok": False, "code": "COMPANY_RESET_FORBIDDEN"}
    assert await get_company_migration_reset_eligibility(session, s.company_id) == forbidden
    assert (
      await reset_company_for_migration(
        session, s.company_id, confirmed_name="Test AB", reason=REASON, confirm_no_filed_declarations=True, confirm_retained_archive=True
      )
      == forbidden
    )
    await untouched(session, s, 1)

  async def test_returns_not_found_to_outsiders_and_forbidden_to_non_owner_members(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    outsider, admin = await insert_user(session), await insert_user(session)
    await insert_company_member(session, s.company_id, admin, "admin")

    not_found, forbidden = {"ok": False, "code": "COMPANY_RESET_NOT_FOUND"}, {"ok": False, "code": "COMPANY_RESET_FORBIDDEN"}
    assert await preview(session, s, user_id=outsider) == not_found
    assert await preview(session, s, user_id=admin) == forbidden
    assert await execute(session, s, user_id=outsider) == not_found
    assert await execute(session, s, user_id=admin) == forbidden

  async def test_fails_closed_on_locks_filings_live_bank_sync_and_age(self, session: AsyncSession) -> None:
    locked = await seed_company(session, is_closed=True)
    assert await blockers(session, locked) == [{"code": "locked_or_closed_periods", "count": 1}]

    authority = [{"code": "authority_submission_detected", "count": 1}]
    filed = await seed_company(session)
    await skv_call(session, filed, "agi/submit")
    assert await blockers(session, filed) == authority

    vat_filed = await seed_company(session)
    await skv_call(session, vat_filed, "declaration/submit")
    assert await blockers(session, vat_filed) == authority

    vat_draft = await seed_company(session)
    await skv_state(session, vat_draft, "submission_202606", {"status": "draft_saved", "redovisningsperiod": "202606"})
    assert await blockers(session, vat_draft) == authority

    agi_pending = await seed_company(session)
    await agi_awaiting_signature(session, agi_pending)
    await skv_state(session, agi_pending, "agi_submission_2026-08", {"status": "underlag_submitted", "period": "2026-08"})
    assert await blockers(session, agi_pending) == authority

    rot_rut = await seed_company(session)
    await rot_file(session, rot_rut)
    assert await blockers(session, rot_rut) == authority

    bank = await seed_company(session)
    await live_bank(session, bank)
    assert await blockers(session, bank) == [{"code": "live_bank_connections", "count": 1}]

    # A bank file import, not a legacy SIE row: a sie_imports row without a durable job cannot claim 'pending'.
    importing = await seed_company(session)
    await pending_bank_file(session, importing)
    assert await blockers(session, importing) == [{"code": "imports_in_progress", "count": 1}]

    def integrations(count: int) -> list[dict[str, Any]]:
      return [{"code": "active_integrations_or_schedules", "count": count}]

    automated = await seed_company(session)
    await pending_connection(session, automated, "stripe")
    assert await blockers(session, automated) == integrations(1)

    pos = await seed_company(session)
    await pending_connection(session, pos, "zettle")
    assert await blockers(session, pos) == integrations(1)
    # A live POS sales connection adds to the same blocker; an ended one does not count.
    await tills(session, pos, "venue-1", "venue-2")
    await run(
      session,
      """UPDATE pos_connections SET status = 'disconnected', ended_at = now(), connection_handle = NULL
          WHERE company_id = :c AND venue_ref = 'venue-2'""",
      c=pos.company_id,
    )
    assert await blockers(session, pos) == integrations(2)
    only_tills = await seed_company(session)
    await tills(session, only_tills, "venue-1")
    assert await blockers(session, only_tills) == integrations(1)

    busy = await seed_company(session)
    await queued_operation(session, busy)
    assert await blockers(session, busy) == [{"code": "background_work_in_progress", "count": 1}]

    # The self-service window is 90 days from creation.
    old = await seed_company(session)
    await created_days_ago(session, old, 91)
    assert await blockers(session, old) == [{"code": "migration_window_expired", "count": 1}]
    recent = await seed_company(session)
    await created_days_ago(session, recent, 89)
    assert await blockers(session, recent) == []
    snapshot = await company_migration_reset_snapshot(session, recent.company_id)
    window = "SELECT extract(day FROM CAST(CAST(:ends AS text) AS timestamptz) - created_at)::int FROM companies WHERE id = :c"
    assert await scalar(session, window, ends=snapshot["window_ends_at"], c=recent.company_id) == 90

    sandbox = await seed_company(session)
    await settings(session, sandbox, "Sandbox AB", entity_type="aktiebolag", is_sandbox=True)
    assert await blockers(session, sandbox) == [{"code": "sandbox_company", "count": 1}]

  async def test_lists_combined_blockers_in_a_fixed_order(self, session: AsyncSession) -> None:
    """The preview's order is part of the contract: the UI renders the blockers in it."""
    # Every counted blocker, Zettle and POS folded into the integrations count.
    everything = await seed_company(session)
    await insert_posted_journal_entry(session, everything, voucher_number=1)
    await run(
      session,
      """INSERT INTO invoices (user_id, company_id, invoice_number, invoice_date, due_date, status)
         VALUES (:u, :c, 1, '2026-08-01', '2026-08-31', 'sent')""",
      u=everything.user_id,
      c=everything.company_id,
    )
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=everything.fiscal_period_id)
    await settings(session, everything, "Sandbox AB", entity_type="aktiebolag", is_sandbox=True)
    await live_bank(session, everything)
    await pending_bank_file(session, everything)
    await pending_connection(session, everything, "stripe")
    await pending_connection(session, everything, "zettle")
    await tills(session, everything, "venue-1")
    await queued_operation(session, everything)
    # Five authority evidence sources, one each: an AGI submit, a direct VAT submit for another period, an unlogged VAT
    # draft, an AGI awaiting signature (row and cache are one workflow) and a generated ROT file.
    await skv_call(session, everything, "agi/submit")
    await skv_call(session, everything, "declaration/submit", "202605")
    await skv_state(session, everything, "submission_202606", {})
    await skv_state(session, everything, "agi_submission_2026-08", {})
    await agi_awaiting_signature(session, everything)
    await rot_file(session, everything)
    await run(session, "UPDATE companies SET created_at = now() - interval '91 days', archived_at = now() WHERE id = :c", c=everything.company_id)
    assert await blockers(session, everything) == [
      {"code": "company_already_archived", "count": 1},
      {"code": "migration_window_expired", "count": 1},
      {"code": "sandbox_company", "count": 1},
      {"code": "locked_or_closed_periods", "count": 1},
      {"code": "live_bank_connections", "count": 1},
      {"code": "imports_in_progress", "count": 1},
      {"code": "active_integrations_or_schedules", "count": 3},
      {"code": "background_work_in_progress", "count": 1},
      {"code": "authority_submission_detected", "count": 5},
    ]

    # The two late appends: a Zettle-only integration after the authority blocker, and a durable SIE job (background
    # work too) that replaces the counted import blocker with a count-less one at the end.
    late = await seed_company(session)
    await live_bank(session, late)
    await pending_bank_file(session, late)
    await pending_connection(session, late, "zettle")
    await rot_file(session, late)
    await running_sie_job(session, late)
    assert await blockers(session, late) == [
      {"code": "live_bank_connections", "count": 1},
      {"code": "background_work_in_progress", "count": 1},
      {"code": "authority_submission_detected", "count": 1},
      {"code": "active_integrations_or_schedules", "count": 1},
      {"code": "imports_in_progress"},
    ]

    # A POS connection with no other integration comes after even that.
    only_tills = await seed_company(session)
    await live_bank(session, only_tills)
    await tills(session, only_tills, "venue-1", "venue-2")
    await rot_file(session, only_tills)
    await running_sie_job(session, only_tills)
    assert await blockers(session, only_tills) == [
      {"code": "live_bank_connections", "count": 1},
      {"code": "background_work_in_progress", "count": 1},
      {"code": "authority_submission_detected", "count": 1},
      {"code": "imports_in_progress"},
      {"code": "active_integrations_or_schedules", "count": 2},
    ]

  async def test_retains_drafts_postings_linked_documents_and_voucher_sequence_state_instead_of_blocking(self, session: AsyncSession) -> None:
    draft = await seed_company(session)
    await insert_draft_journal_entry(session, draft)
    assert await blockers(session, draft) == []
    assert (await preview(session, draft))["eligibility"]["counts"]["journal_entries"] == 1

    s = await seed_company(session)
    import_entry = await insert_posted_journal_entry(session, s, voucher_number=40, source_type="import")
    manual_entry = await insert_posted_journal_entry(session, s, voucher_number=41)
    document = uuid4()
    await run(
      session,
      """INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, upload_source, journal_entry_id)
         VALUES (:id, :u, :c, :path, 'posted-underlag.pdf', :sha, 'file_upload', :je)""",
      id=document,
      u=s.user_id,
      c=s.company_id,
      path=f"{s.company_id}/posted-underlag.pdf",
      sha="b" * 64,
      je=import_entry,
    )
    await run(
      session,
      "INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 41)",
      u=s.user_id,
      c=s.company_id,
      p=s.fiscal_period_id,
    )
    assert await blockers(session, s) == []
    counts = (await preview(session, s))["eligibility"]["counts"]
    assert {k: counts[k] for k in ("journal_entries", "journal_entry_lines", "committed_import_entries", "voucher_sequences", "documents")} == {
      "journal_entries": 2,
      "journal_entry_lines": 4,
      "committed_import_entries": 1,
      "voucher_sequences": 1,
      "documents": 1,
    }

    result = await execute(session, s, reason="The fiscal years were imported in the wrong order.")
    assert (result["ok"], result["source_company_id"], result["counts"]) == (True, str(s.company_id), counts)
    assert await row(
      session,
      """SELECT
           (SELECT archived_at IS NOT NULL FROM companies WHERE id = :c) AS source_archived,
           (SELECT count(*) FROM journal_entries WHERE id IN (:e1, :e2) AND company_id = :c AND status = 'posted') AS entries,
           EXISTS (SELECT 1 FROM document_attachments WHERE id = :d AND company_id = :c AND journal_entry_id = :e1) AS linked_document,
           (SELECT last_number FROM voucher_sequences WHERE company_id = :c AND voucher_series = 'A') AS last_number,
           (SELECT source_counts ->> 'journal_entries' FROM company_migration_resets WHERE source_company_id = :c) AS recorded_entries""",
      c=s.company_id,
      e1=import_entry,
      e2=manual_entry,
      d=document,
    ) == {"source_archived": True, "entries": 2, "linked_document": True, "last_number": 41, "recorded_entries": "2"}
    tables = ("journal_entries", "voucher_sequences")
    assert await rows_of(session, result["replacement_company_id"], tables) == dict.fromkeys(tables, 0)

  async def test_retains_customer_and_supplier_invoice_records_instead_of_blocking(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session,
      """INSERT INTO invoices (user_id, company_id, invoice_number, invoice_date, due_date, status)
         VALUES (:u, :c, 1, '2026-08-01', '2026-08-31', 'sent')""",
      u=s.user_id,
      c=s.company_id,
    )
    supplier = uuid4()
    await run(session, "INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantor AB')", id=supplier, u=s.user_id, c=s.company_id)
    await run(
      session,
      """INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
         VALUES (:u, :c, :s, 1, 'SUP-1', '2026-08-01', '2026-08-31')""",
      u=s.user_id,
      c=s.company_id,
      s=supplier,
    )
    assert await blockers(session, s) == []
    counts = (await preview(session, s))["eligibility"]["counts"]
    tables = ("invoices", "supplier_invoices", "suppliers")
    assert {t: counts[t] for t in tables} == dict.fromkeys(tables, 1)

    result = await execute(session, s, reason="The invoice import mapped the wrong accounts.")
    assert (result["ok"], result["source_company_id"]) == (True, str(s.company_id))
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=s.company_id) is True
    assert await rows_of(session, s.company_id, tables) == dict.fromkeys(tables, 1)
    assert await rows_of(session, result["replacement_company_id"], tables) == dict.fromkeys(tables, 0)

  async def test_write_closes_retained_filing_and_connection_evidence_after_reset(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await settings(session, s, "Test AB")
    salary_run, replacement_run = uuid4(), uuid4()
    insert_run = "INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date) VALUES (:id, :c, :u, 2026, :m, :d)"
    await run(session, insert_run, id=salary_run, c=s.company_id, u=s.user_id, m=8, d=date(2026, 8, 25))
    result = await execute(session, s)
    assert result["ok"] is True
    replacement = result["replacement_company_id"]
    link = "SELECT count(*) FROM company_migration_resets WHERE source_company_id = :c AND replacement_company_id = :r"
    assert await scalar(session, link, c=s.company_id, r=replacement) == 1

    async with refused(session, "source records are immutable"):
      await run(session, "UPDATE salary_runs SET status = 'review' WHERE id = :id", id=salary_run)
    async with refused(session, "source records are immutable"):
      await run(session, "UPDATE company_settings SET company_name = 'Changed' WHERE company_id = :c", c=s.company_id)
    async with refused(session, "source company is immutable"):
      await run(session, "UPDATE companies SET name = 'Changed' WHERE id = :c", c=s.company_id)
    await run(session, insert_run, id=replacement_run, c=replacement, u=s.user_id, m=9, d=date(2026, 9, 25))
    async with refused(session, "source records are immutable"):
      await run(session, "UPDATE salary_runs SET company_id = :c WHERE id = :id", c=s.company_id, id=replacement_run)
    async with refused(session, "source records are immutable"):
      await skv_call(session, s, "declaration/validate")
    async with refused(session, "source authority workflow state is immutable"):
      await skv_state(session, s, "submission_202606", {"status": "draft_locked", "redovisningsperiod": "202606"})
    async with refused(session, "source authority workflow state is immutable"):
      await skv_state(session, s, "agi_submission_2026-08", {"status": "underlag_submitted", "period": "2026-08"})

    guarded = [
      "agi_declarations",
      "arsredovisning_submissions",
      "bank_connections",
      "company_settings",
      "rot_rut_payout_requests",
      "salary_line_items",
      "salary_payment_files",
      "salary_run_employees",
      "salary_runs",
      "skatteverket_api_audit_log",
    ]
    found = await session.execute(
      text("""
        SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND NOT t.tgisinternal
           AND t.tgname = left(c.relname || '_block_migration_reset_source_mutation', 63) AND c.relname = ANY(:tables)
         ORDER BY c.relname
      """),
      {"tables": guarded},
    )
    assert list(found.scalars()) == guarded

  async def test_does_not_archive_or_create_anything_when_execution_is_ineligible(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    result = await execute(session, s)
    assert (result["ok"], result["code"]) == (False, "COMPANY_RESET_INELIGIBLE")
    assert result["details"]["blockers"] == [{"code": "locked_or_closed_periods", "count": 1}]
    await untouched(session, s, 1)

  async def test_rolls_back_the_archive_and_replacement_when_an_audit_write_fails(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session,
      """CREATE FUNCTION public.pg_test_fail_company_reset_audit() RETURNS trigger LANGUAGE plpgsql AS
         $f$ BEGIN RAISE EXCEPTION 'forced reset audit failure'; END; $f$""",
    )
    await run(
      session,
      """CREATE TRIGGER pg_test_fail_company_reset_audit BEFORE INSERT ON company_migration_resets
         FOR EACH ROW EXECUTE FUNCTION public.pg_test_fail_company_reset_audit()""",
    )
    # No savepoint of the test's own: the reset undoes what it wrote and leaves the caller's transaction usable.
    with pytest.raises(DBAPIError, match="forced reset audit failure"):
      await execute(session, s)
    await untouched(session, s, 1)
    assert await scalar(session, "SELECT count(*) FROM team_members WHERE user_id = :u", u=s.user_id) == 0

  async def test_moves_the_invoice_sending_domain_to_the_replacement_with_its_verification_intact(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    domain, registration = f"reset-{uuid4().hex[:8]}.example", f"rd_{uuid4()}"
    before = await row(
      session,
      """INSERT INTO company_sending_domains
           (company_id, domain, status, sender_local_part, resend_domain_id, dns_records, verified_at, last_checked_at)
         VALUES (:c, :d, 'verified', 'ekonomi', :r, CAST('[{"record":"DKIM"}]' AS jsonb), now(), now())
         RETURNING id, status, sender_local_part, resend_domain_id, dns_records, verified_at""",
      c=s.company_id,
      d=domain,
      r=registration,
    )
    # The reset runs as the signed-in owner, so the sending-domain tenant guard is live for the move.
    result = await execute(session, s)
    assert result["ok"] is True
    moved = await row(
      session,
      """SELECT id, status, sender_local_part, resend_domain_id, dns_records, verified_at, CAST(company_id AS text) AS company_id
           FROM company_sending_domains WHERE domain = :d""",
      d=domain,
    )
    assert moved == {**before, "company_id": result["replacement_company_id"]}
    transferred = "SELECT confirmation_snapshot -> 'sending_domains_transferred' FROM company_migration_resets WHERE id = :r"
    assert await scalar(session, transferred, r=result["reset_id"]) == 1

    # Only the recorded source to replacement direction passes the guard.
    async with as_user(session, s.user_id):
      async with refused(session, "server-managed"):
        await run(session, "UPDATE company_sending_domains SET company_id = :c WHERE domain = :d", c=s.company_id, d=domain)

  async def test_records_zero_sending_domains_transferred_for_a_company_without_one(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await execute(session, s)
    assert result["ok"] is True
    snapshot = await scalar(session, "SELECT confirmation_snapshot FROM company_migration_resets WHERE id = :r", r=result["reset_id"])
    created_at = await scalar(session, "SELECT to_jsonb(created_at) FROM companies WHERE id = :c", c=s.company_id)
    assert snapshot == {
      "confirmed_name": "Test AB",
      "confirmed_no_filed_declarations": True,
      "confirmed_retained_archive": True,
      "source_created_at": created_at,
      "provider_consents_transferred": 0,
      "active_inboxes_transferred": 1,
      "inbound_domains_transferred": 0,
      "sending_domains_transferred": 0,
      "pending_invitations_transferred": 0,
    }

  async def test_requires_the_exact_display_name_audit_reason_and_both_attestations(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await settings(session, s, "Visat Namn AB", entity_type="aktiebolag", org_number="5590000000", onboarding_complete=True)
    # The settings name reaches companies.name too, so drift it back: the shown name is the settings' one.
    await run(session, "UPDATE companies SET name = 'Test AB' WHERE id = :c", c=s.company_id)

    assert await execute(session, s) == {"ok": False, "code": "COMPANY_RESET_CONFIRMATION_MISMATCH"}
    assert await execute(session, s, name="Visat Namn AB", reason="Too short") == {"ok": False, "code": "COMPANY_RESET_REASON_INVALID"}
    required = {"ok": False, "code": "COMPANY_RESET_CONFIRMATION_REQUIRED"}
    assert await execute(session, s, name="Visat Namn AB", no_filings=False) == required
    assert await execute(session, s, name="Visat Namn AB", retained_archive=False) == required
    await untouched(session, s, 1)

  async def test_atomically_archives_and_replaces_while_retaining_every_source_record_unchanged(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member, late_member, late_team_member = [await insert_user(session) for _ in range(3)]
    team = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Test team', :u) RETURNING id", u=s.user_id)
    await run(session, "INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')", t=team, u=s.user_id)
    await run(session, "UPDATE companies SET team_id = :t WHERE id = :c", t=team, c=s.company_id)
    await insert_company_member(session, s.company_id, member, "member")
    await run(session, "UPDATE company_members SET source = 'team' WHERE company_id = :c AND user_id = :u", c=s.company_id, u=member)
    # The replacement is the same legal entity: values above 1 pin that the invoice and arrival series continue. The
    # source is an onboarded company that finished its setup checklist.
    await settings(
      session,
      s,
      "Migration AB",
      entity_type="aktiebolag",
      org_number="5590000001",
      onboarding_complete=True,
      onboarding_step=4,
      next_invoice_number=41,
      next_arrival_number=17,
      initial_setup_path="migration",
    )
    await run(session, "UPDATE company_settings SET initial_setup_completed_at = now() WHERE company_id = :c", c=s.company_id)
    sie_import = await scalar(
      session,
      """INSERT INTO sie_imports (user_id, company_id, filename, file_hash, sie_type, status)
         VALUES (:u, :c, 'migration.se', :h, 4, 'completed') RETURNING id""",
      u=s.user_id,
      c=s.company_id,
      h=str(uuid4()),
    )
    transaction = await insert_transaction(session, s.company_id, s.user_id)
    document = await scalar(
      session,
      """INSERT INTO document_attachments (user_id, company_id, storage_path, file_name, sha256_hash, upload_source)
         VALUES (:u, :c, :path, 'underlag.pdf', :sha, 'file_upload') RETURNING id""",
      u=s.user_id,
      c=s.company_id,
      path=f"{s.company_id}/underlag.pdf",
      sha="a" * 64,
    )
    consent = await scalar(
      session,
      "INSERT INTO provider_consents (company_id, name, status, provider) VALUES (:c, 'migration-source', 1, 'fortnox') RETURNING id",
      c=s.company_id,
    )
    invite = await scalar(
      session,
      """INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
         VALUES (:c, 'invitee@example.com', 'member', :h, :u, 'pending', now() + interval '1 day') RETURNING id""",
      c=s.company_id,
      h=str(uuid4()),
      u=s.user_id,
    )
    await set_active_company(session, s.user_id, s.company_id)

    async def trial(company_id: UUID | str) -> list[tuple[str, Any]]:
      grants = await session.execute(
        text("SELECT capability_key, expires_at FROM capability_grants WHERE company_id = :c AND source = 'trial' ORDER BY capability_key"),
        {"c": company_id},
      )
      return [(g.capability_key, g.expires_at) for g in grants]

    # A trial that began ten days ago, so a new one could not pass for it.
    await run(session, "UPDATE capability_grants SET expires_at = expires_at - interval '10 days' WHERE company_id = :c AND source = 'trial'", c=s.company_id)
    original_trial = await trial(s.company_id)
    assert original_trial

    result = await execute(session, s, name="Migration AB", reason="The imported fiscal periods were mapped incorrectly.")
    assert (result["ok"], result["source_company_id"]) == (True, str(s.company_id))
    replacement = result["replacement_company_id"]

    archived = await row(session, "SELECT archived_at, archived_by, to_jsonb(archived_at) AS stamp FROM companies WHERE id = :c", c=s.company_id)
    assert archived["archived_at"] is not None
    assert (archived["archived_by"], archived["stamp"]) == (s.user_id, result["archived_at"])

    tables = ("journal_entries", "transactions", "document_attachments", "fiscal_periods", "voucher_sequences", "sie_imports")
    assert await rows_of(session, s.company_id, tables) == {
      "journal_entries": 0,
      "transactions": 1,
      "document_attachments": 1,
      "fiscal_periods": 1,
      "voucher_sequences": 0,
      "sie_imports": 1,
    }
    for table, kept in (("transactions", transaction), ("document_attachments", document), ("sie_imports", sie_import)):
      assert await scalar(session, f"SELECT company_id FROM {table} WHERE id = :id", id=kept) == s.company_id
    assert await rows_of(session, replacement, tables) == dict.fromkeys(tables, 0)
    assert await scalar(session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c", c=replacement) > 0
    assert await scalar(session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=replacement) == 1

    assert await row(
      session,
      """SELECT
           (SELECT CAST(company_id AS text) FROM provider_consents WHERE id = :consent) AS provider_company,
           (SELECT CAST(company_id AS text) FROM company_invitations WHERE id = :invite) AS invitation_company,
           (SELECT CAST(active_company_id AS text) FROM user_preferences WHERE user_id = :u) AS active_company,
           (SELECT count(*) FROM company_members WHERE company_id = :r) AS members,
           (SELECT count(*) FROM company_members WHERE company_id = :r AND source = 'team') AS team_members,
           (SELECT count(*) FROM company_inboxes WHERE company_id = :c AND status = 'active') AS source_inboxes,
           (SELECT count(*) FROM company_inboxes WHERE company_id = :r AND status = 'active') AS replacement_inboxes""",
      consent=consent,
      invite=invite,
      u=s.user_id,
      c=s.company_id,
      r=replacement,
    ) == {
      "provider_company": replacement,
      "invitation_company": replacement,
      "active_company": replacement,
      "members": 2,
      "team_members": 1,
      "source_inboxes": 0,
      "replacement_inboxes": 1,
    }
    # The replacement inherits "onboarded" with the answers it was copied from; the setup checklist re-opens instead.
    assert await row(
      session,
      """SELECT company_name, org_number, next_invoice_number, next_arrival_number, onboarding_complete, onboarding_step,
                initial_setup_path, initial_setup_completed_at
           FROM company_settings WHERE company_id = :r""",
      r=replacement,
    ) == {
      "company_name": "Migration AB",
      "org_number": "5590000001",
      "next_invoice_number": 41,
      "next_arrival_number": 17,
      "onboarding_complete": True,
      "onboarding_step": 4,
      "initial_setup_path": None,
      "initial_setup_completed_at": None,
    }
    assert await trial(replacement) == original_trial

    audit = await row(
      session,
      "SELECT source_counts, reason, actor_id FROM company_migration_resets WHERE id = :id AND source_company_id = :c AND replacement_company_id = :r",
      id=result["reset_id"],
      c=s.company_id,
      r=replacement,
    )
    assert (audit["reason"], audit["actor_id"]) == ("The imported fiscal periods were mapped incorrectly.", s.user_id)
    assert {k: audit["source_counts"][k] for k in ("documents", "journal_entry_lines", "sie_imports")} == {
      "documents": 1,
      "journal_entry_lines": 0,
      "sie_imports": 1,
    }
    logged = "SELECT count(*) FROM audit_log WHERE record_id IN (:c, :r) AND new_state ->> 'migration_reset_id' = :id"
    assert await scalar(session, logged, c=s.company_id, r=replacement, id=result["reset_id"]) == 2

    await run(session, "INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')", t=team, u=late_team_member)
    joined = await session.execute(text("SELECT CAST(company_id AS text) FROM company_members WHERE user_id = :u"), {"u": late_team_member})
    assert list(joined.scalars()) == [replacement]

    async with refused(session, "cannot be modified or deleted"):
      await run(session, "UPDATE company_migration_resets SET reason = 'Changed after the fact' WHERE id = :id", id=result["reset_id"])
    async with refused(session, "cannot be modified or deleted"):
      await run(session, "DELETE FROM company_migration_resets WHERE id = :id", id=result["reset_id"])
    async with refused(session, "cannot be modified or deleted"):
      await run(session, "TRUNCATE company_migration_resets")
    async with refused(session, "archived migration reset source"):
      await insert_company_member(session, s.company_id, late_member, "member")
    async with refused(session, "source records are immutable"):
      await run(session, "UPDATE transactions SET description = 'Changed' WHERE id = :id", id=transaction)
    async with refused(session, "source records are immutable"):
      await run(
        session,
        "INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 1)",
        u=s.user_id,
        c=s.company_id,
        p=s.fiscal_period_id,
      )
    async with refused(session, "archive markers are immutable"):
      await run(session, "UPDATE companies SET archived_at = NULL WHERE id = :c", c=s.company_id)


async def add_team(session: AsyncSession, user_id: UUID, kind: str, month: int) -> UUID:
  team = await scalar(
    session,
    "INSERT INTO teams (name, created_by, kind, created_at) VALUES (:n, :u, :k, make_timestamptz(2026, :m, 1, 0, 0, 0, 'UTC')) RETURNING id",
    n="Byrån" if kind == "byra" else "Personal",
    u=user_id,
    k=kind,
    m=month,
  )
  await run(session, "INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')", t=team, u=user_id)
  return team


async def team_of(session: AsyncSession, company_id: UUID | str) -> UUID | None:
  return await scalar(session, "SELECT team_id FROM companies WHERE id = :c", c=company_id)


async def members_of(session: AsyncSession, company_id: str) -> list[tuple[UUID, str, str]]:
  members = await session.execute(text("SELECT user_id, role, source FROM company_members WHERE company_id = :c"), {"c": company_id})
  return [(m.user_id, m.role, m.source) for m in members]


class TestTheReplacementTeam:
  """A company made through POST /api/v1/companies or the MCP tools without a named team had none, and its reset once
  handed the replacement no team either, although the owner has a personal one."""

  async def test_gives_a_company_without_a_team_the_owners_personal_team_never_an_older_byra_team(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await add_team(session, s.user_id, "byra", 1)
    personal = await add_team(session, s.user_id, "personal", 2)
    result = await execute(session, s)
    assert result["ok"] is True
    assert await team_of(session, result["replacement_company_id"]) == personal
    # The source is retained unchanged, and the owner stays the replacement's owner: the team's sync adds no second row.
    assert await team_of(session, s.company_id) is None
    assert await members_of(session, result["replacement_company_id"]) == [(s.user_id, "owner", "direct")]

  async def test_gives_the_replacement_a_new_personal_team_when_the_owner_has_none(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await execute(session, s)
    assert result["ok"] is True
    teams = await session.execute(
      text("SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id = t.id WHERE tm.user_id = :u AND t.kind = 'personal'"), {"u": s.user_id}
    )
    assert list(teams.scalars()) == [await team_of(session, result["replacement_company_id"])]
    assert await members_of(session, result["replacement_company_id"]) == [(s.user_id, "owner", "direct")]

  async def test_keeps_the_sources_byra_team_though_the_owner_has_a_personal_team(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await add_team(session, s.user_id, "personal", 1)
    byra = await add_team(session, s.user_id, "byra", 2)
    await run(session, "UPDATE companies SET team_id = :t WHERE id = :c", t=byra, c=s.company_id)
    result = await execute(session, s)
    assert result["ok"] is True
    assert await team_of(session, result["replacement_company_id"]) == byra
    assert await team_of(session, s.company_id) == byra

  async def test_gives_the_owners_personal_team_on_a_support_run_reset_too(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    personal = await add_team(session, s.user_id, "personal", 2)
    result = await support_reset_company_for_migration(
      session, s.company_id, s.user_id, confirmed_name="Test AB", case_ref="case-1", support_actor="support", reason=REASON
    )
    assert (result["ok"], result["support_case"]) == (True, "case-1")
    assert await team_of(session, result["replacement_company_id"]) == personal
    assert await team_of(session, s.company_id) is None
    # The owner's identity ends with the call.
    assert await scalar(session, "SELECT app.current_user_id()") is None

  async def test_makes_no_team_when_the_reset_is_refused(self, session: AsyncSession) -> None:
    mismatch, closed = await seed_company(session), await seed_company(session, is_closed=True)
    for s, name, code in ((mismatch, "Fel Namn AB", "COMPANY_RESET_CONFIRMATION_MISMATCH"), (closed, "Test AB", "COMPANY_RESET_INELIGIBLE")):
      result = await execute(session, s, name=name)
      assert (result["ok"], result["code"]) == (False, code)
      assert await scalar(session, "SELECT count(*) FROM team_members WHERE user_id = :u", u=s.user_id) == 0


class TestTheRoute:
  """Not in Accounted: its route suite mocks the RPCs (tests/tenancy/test_company_routes.py), this one runs them."""

  async def test_previews_and_resets_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    eligibility = (await client.get(f"/company/{company}/migration-reset")).json()["data"]
    assert (eligibility["eligible"], eligibility["blockers"], eligibility["company_id"]) == (True, [], str(company))
    body = {
      "confirm_name": eligibility["display_name"],
      "reason": "Den första migreringen fick fel periodindelning.",
      "confirm_no_filed_declarations": True,
      "confirm_retained_archive": True,
    }
    response = await client.post(f"/company/{company}/migration-reset", json=body)
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["sourceCompanyId"], data["retainedCounts"]) == (str(company), eligibility["counts"])
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company) is True
    assert await scalar(session, "SELECT archived_at IS NULL FROM companies WHERE id = :c", c=data["replacementCompanyId"]) is True


class TestReplacementOnboarding:
  """What tests/pg/migration-reset-onboarded-backfill.pg.test.ts holds of the reset itself: a replacement is as onboarded
  as the company it replaces, else Hem redirects to /onboarding, which only creates NEW companies. Its other cases replay
  20260920190800's one-time backfill of replacements made before that, which Fortknox never had."""

  @pytest.mark.parametrize(("complete", "at_step"), [(True, 4), (False, 2)])
  async def test_the_live_tail_of_a_reset_chain_is_as_onboarded_as_its_root(self, session: AsyncSession, complete: bool, at_step: int) -> None:
    root = await seed_company(session)
    await settings(session, root, "Test AB", entity_type="aktiebolag", org_number="5590000001", onboarding_complete=complete, onboarding_step=at_step)
    company = root
    for _ in range(2):
      result = await execute(session, company)
      assert result["ok"] is True
      company = Seeded(root.user_id, UUID(result["replacement_company_id"]), root.fiscal_period_id)
      state = await row(session, "SELECT onboarding_complete, onboarding_step FROM company_settings WHERE company_id = :c", c=company.company_id)
      assert state == {"onboarding_complete": complete, "onboarding_step": at_step}
